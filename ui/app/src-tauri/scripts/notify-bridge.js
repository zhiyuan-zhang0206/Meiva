// meiva:note
// Polls the host's notification snapshot and reconciles it into native notifications on macOS and
// Android. The host derives both notifications from durable agent state; this bridge keeps only
// the set it has presented in this webview session, alerts new tags, silently replaces changed
// content, retracts tags that left the snapshot or are suppressed while their agent is being
// viewed, and opens the tapped notification's agent in-app.
// meiva:link ui/app/docs/notifications.md
(function () {
  if (window.top !== window) return;
  if (location.protocol === "tauri:" || location.hostname === "tauri.localhost") return;
  if (window.__MEIVA_APP_NOTIFY__) return;

  var POLL_MS = 15000;
  var FETCH_TIMEOUT_MS = 5000;
  var BROWSER_ORIGIN_HEADER = "X-Meiva-Browser-Origin";
  var MAX_TAG_CHARS = 128;
  var MAX_SUBJECT_CHARS = 1024;
  var MAX_BODY_CHARS = 1024;
  var UUID_PATTERN =
    /^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;
  var NOTIFICATION_KEYS = {
    tag: true,
    kind: true,
    agent: true,
    alias: true,
    subject: true,
    body: true,
  };

  function start() {
    var cfg = window.__MEIVA_APP__;
    if (!cfg) return false;
    var base = cfg.gatewayUrl || cfg.entryUrl;
    if (!base) return false;

    var pageOrigin;
    try {
      var gateway = new URL(base);
      if (gateway.protocol !== "http:" && gateway.protocol !== "https:") return false;
      pageOrigin = new URL(window.location.href).origin;
      if (pageOrigin === "null") return false;
      if (gateway.origin !== pageOrigin) {
        console.error(
          "[meiva-app] notifications poll the console origin " + pageOrigin +
          "; pinned gateway " + gateway.origin + " is not supported"
        );
        return false;
      }
    } catch (error) {
      console.error("[meiva-app] invalid notification endpoint", error);
      return false;
    }

    window.__MEIVA_APP_NOTIFY__ = true;

    var endpoint = "/api/notifications";
    var presented = new Map();
    var latest = null;
    var hasSnapshot = false;
    var pollTimer = null;
    var checkingClick = false;
    var polling = false;
    var navigating = false;

    function invoke(command, args) {
      var target = cfg && typeof cfg.invoke === "function" ? cfg : window.__TAURI_INTERNALS__;
      return Promise.resolve().then(function () {
        return target.invoke(command, args);
      });
    }

    function notify(mode, tag, agent, title, body) {
      invoke("app_notify", {
        mode: mode,
        agent: agent,
        tag: tag,
        title: title,
        body: body,
      }).catch(function (error) {
        console.error("[meiva-app] notification failed", error);
      });
    }

    function isObject(value) {
      return typeof value === "object" && value !== null && !Array.isArray(value);
    }

    function codePointLength(value) {
      return Array.from(value).length;
    }

    function compareCodePoints(left, right) {
      var a = Array.from(left);
      var b = Array.from(right);
      var length = Math.min(a.length, b.length);
      for (var index = 0; index < length; index += 1) {
        var x = a[index].codePointAt(0);
        var y = b[index].codePointAt(0);
        if (x !== y) return x < y ? -1 : 1;
      }
      return a.length === b.length ? 0 : a.length < b.length ? -1 : 1;
    }

    // meiva:note
    // The snapshot is a wire boundary: a malformed response is ignored rather than half-applied,
    // so a bad frame never invents, replaces or retracts notifications. Lengths are counted in
    // Unicode code points, matching the host contract rather than JavaScript's UTF-16 units.
    // meiva:link ui/app/docs/notifications.md
    function parseNotification(raw) {
      if (!isObject(raw)) return null;
      var keys = Object.keys(raw);
      for (var index = 0; index < keys.length; index += 1) {
        if (!NOTIFICATION_KEYS[keys[index]]) return null;
      }
      if (
        typeof raw.tag !== "string" ||
        codePointLength(raw.tag) < 1 ||
        codePointLength(raw.tag) > MAX_TAG_CHARS
      ) {
        return null;
      }
      if (raw.kind !== "question" && raw.kind !== "unread") return null;
      if (typeof raw.agent !== "string" || !UUID_PATTERN.test(raw.agent)) return null;
      if (raw.alias !== null) {
        if (
          typeof raw.alias !== "number" ||
          !Number.isSafeInteger(raw.alias) ||
          raw.alias <= 0
        ) {
          return null;
        }
      }
      if (
        typeof raw.subject !== "string" ||
        codePointLength(raw.subject) < 1 ||
        codePointLength(raw.subject) > MAX_SUBJECT_CHARS
      ) {
        return null;
      }
      if (
        raw.body !== null &&
        (typeof raw.body !== "string" || codePointLength(raw.body) > MAX_BODY_CHARS)
      ) {
        return null;
      }
      return {
        tag: raw.tag,
        kind: raw.kind,
        agent: raw.agent,
        alias: raw.alias,
        subject: raw.subject,
        body: raw.body,
      };
    }

    function parseSnapshot(raw) {
      if (!isObject(raw)) return null;
      var keys = Object.keys(raw);
      if (keys.length !== 2 || !Array.isArray(raw.unavailable_hosts)) return null;
      for (var hostIndex = 0; hostIndex < raw.unavailable_hosts.length; hostIndex += 1) {
        var host = raw.unavailable_hosts[hostIndex];
        if (typeof host !== "string" || !host.trim()) return null;
        if (hostIndex > 0 && compareCodePoints(raw.unavailable_hosts[hostIndex - 1], host) >= 0) return null;
      }
      if (!Array.isArray(raw.notifications)) return null;
      var notifications = [];
      var seen = Object.create(null);
      var previousTag = null;
      for (var index = 0; index < raw.notifications.length; index += 1) {
        var notification = parseNotification(raw.notifications[index]);
        if (!notification || seen[notification.tag]) return null;
        if (previousTag !== null && compareCodePoints(notification.tag, previousTag) <= 0) {
          return null;
        }
        previousTag = notification.tag;
        seen[notification.tag] = true;
        notifications.push(notification);
      }
      return notifications;
    }

    // meiva:note
    // The browser knows which agent the user is looking at: the window must be visible and
    // focused and the console URL must carry exactly one valid `agent_id`, matching either the
    // notification's alias or its canonical agent UUID. Questions are never suppressed. The
    // console's automatic read-state advance uses the same visible-and-focused rule, checked
    // against the shared fixture.
    // meiva:link ui/app/docs/notifications.md
    function openAgentAddress() {
      if (document.visibilityState !== "visible") return null;
      if (typeof document.hasFocus !== "function" || !document.hasFocus()) return null;
      var values = new URLSearchParams(window.location.search).getAll("agent_id");
      if (values.length !== 1) return null;
      var address = values[0];
      if (UUID_PATTERN.test(address)) return address;
      if (!/^[1-9][0-9]*$/.test(address)) return null;
      var alias = Number(address);
      return Number.isSafeInteger(alias) && String(alias) === address ? address : null;
    }

    function isViewing(notification) {
      var open = openAgentAddress();
      if (open === null) return false;
      if (open === notification.agent) return true;
      return notification.alias !== null && open === String(notification.alias);
    }

    function reconcile(notifications) {
      var current = new Map();
      notifications.forEach(function (notification) {
        current.set(notification.tag, notification);
      });

      var retractions = [];
      presented.forEach(function (shown, tag) {
        var next = current.get(tag);
        if (!next || (next.kind === "unread" && isViewing(next))) {
          retractions.push(shown);
        }
      });
      retractions.forEach(function (shown) {
        presented.delete(shown.tag);
        notify("retract", shown.tag, shown.agent, "", "");
      });

      notifications.forEach(function (notification) {
        if (notification.kind === "unread" && isViewing(notification)) return;
        var shown = presented.get(notification.tag);
        var body = notification.body === null ? "" : notification.body;
        presented.set(notification.tag, notification);
        if (!shown) {
          notify("alert", notification.tag, notification.agent, notification.subject, body);
        } else if (shown.subject !== notification.subject || shown.body !== notification.body) {
          notify(
            "replace",
            notification.tag,
            notification.agent,
            notification.subject,
            body
          );
        }
      });
    }

    function reconcileLatest() {
      if (hasSnapshot && latest !== null) reconcile(latest);
    }

    // meiva:note
    // Next.js navigation uses history.pushState/replaceState without emitting popstate. Wrapping
    // those two methods re-evaluates the last snapshot immediately when the open agent changes;
    // the poll tick and popstate/hashchange listeners cover the other URL transitions.
    // meiva:link ui/app/docs/notifications.md
    function watchHistory() {
      if (!window.history || typeof window.history.pushState !== "function") return;
      function wrap(original) {
        return function () {
          var result = original.apply(this, arguments);
          if (!navigating) reconcileLatest();
          return result;
        };
      }
      if (typeof window.history.replaceState === "function") {
        window.history.replaceState = wrap(window.history.replaceState);
      }
      window.history.pushState = wrap(window.history.pushState);
    }

    // meiva:note
    // Open the agent inside the running console rather than reloading the document, so the
    // bridge's in-memory presented map survives the tap and already-presented items are not
    // alerted again. The console's own history/popstate listener selects the agent's address.
    // meiva:link ui/app/docs/notifications.md
    function navigateToAgent(agent) {
      if (
        !window.history ||
        typeof window.history.pushState !== "function" ||
        typeof window.dispatchEvent !== "function"
      ) {
        console.error("[meiva-app] in-app notification navigation is unavailable");
        return false;
      }
      var target = "/?agent_id=" + encodeURIComponent(agent);
      navigating = true;
      try {
        window.history.pushState(null, "", target);
        var event;
        if (typeof PopStateEvent === "function") event = new PopStateEvent("popstate", { state: null });
        else if (typeof Event === "function") event = new Event("popstate");
        else event = { type: "popstate" };
        window.dispatchEvent(event);
      } catch (error) {
        console.error("[meiva-app] could not open the tapped agent", error);
        return false;
      } finally {
        navigating = false;
      }
      return true;
    }

    // meiva:note
    // Consume the native click mailbox once a snapshot is available. The payload names the tapped
    // notification's tag and agent; the agent opens even when the tag has already left the
    // snapshot, so a tap on a stale notification still reaches the right conversation.
    // meiva:link ui/app/docs/notifications.md
    function consumePendingClick() {
      if (!hasSnapshot || checkingClick) return Promise.resolve(false);
      checkingClick = true;
      return invoke("app_take_pending_click")
        .then(function (pending) {
          checkingClick = false;
          if (!isObject(pending)) return false;
          var keys = Object.keys(pending);
          if (keys.length !== 2 || keys.indexOf("tag") === -1 || keys.indexOf("agent") === -1) {
            return false;
          }
          if (
            typeof pending.tag !== "string" ||
            codePointLength(pending.tag) < 1 ||
            codePointLength(pending.tag) > MAX_TAG_CHARS
          ) {
            return false;
          }
          if (typeof pending.agent !== "string" || !UUID_PATTERN.test(pending.agent)) return false;
          return navigateToAgent(pending.agent);
        })
        .catch(function (error) {
          checkingClick = false;
          console.error("[meiva-app] notification click check failed", error);
          return false;
        });
    }

    function fetchSnapshot() {
      var controller = typeof AbortController === "function" ? new AbortController() : null;
      var init = {
        method: "GET",
        headers: (function () {
          var headers = {};
          headers[BROWSER_ORIGIN_HEADER] = pageOrigin;
          return headers;
        })(),
        credentials: "same-origin",
        cache: "no-store",
        mode: "same-origin",
        redirect: "error",
      };
      if (controller !== null) init.signal = controller.signal;
      var timeoutTimer = null;
      var timeout = new Promise(function (_resolve, reject) {
        timeoutTimer = window.setTimeout(function () {
          timeoutTimer = null;
          if (controller !== null) controller.abort();
          reject(new Error("notification snapshot poll timed out"));
        }, FETCH_TIMEOUT_MS);
      });
      function clearTimeoutTimer() {
        if (timeoutTimer !== null) {
          window.clearTimeout(timeoutTimer);
          timeoutTimer = null;
        }
      }
      var request = Promise.resolve().then(function () {
        return fetch(endpoint, init);
      });
      return Promise.race([request, timeout]).then(
        function (response) {
          clearTimeoutTimer();
          if (!response.ok) {
            throw new Error("notification snapshot request failed with " + response.status);
          }
          return response.json();
        },
        function (error) {
          clearTimeoutTimer();
          throw error;
        }
      );
    }

    function schedulePoll() {
      pollTimer = window.setTimeout(poll, POLL_MS);
    }

    function poll() {
      if (polling) return;
      if (pollTimer !== null) window.clearTimeout(pollTimer);
      pollTimer = null;
      polling = true;
      fetchSnapshot()
        .then(function (payload) {
          var notifications = parseSnapshot(payload);
          if (!notifications) throw new Error("invalid notification snapshot");
          hasSnapshot = true;
          return consumePendingClick().then(function () {
            latest = notifications;
            reconcile(latest);
          });
        })
        .catch(function (error) {
          latest = null;
          hasSnapshot = false;
          console.error("[meiva-app] notification snapshot poll failed", error);
        })
        .finally(function () {
          polling = false;
          schedulePoll();
        });
    }

    window.addEventListener("focus", poll);
    window.addEventListener("online", poll);
    window.addEventListener("blur", reconcileLatest);
    document.addEventListener("visibilitychange", function () {
      if (document.visibilityState === "visible") poll();
      else reconcileLatest();
    });
    window.addEventListener("popstate", function () {
      if (!navigating) reconcileLatest();
    });
    window.addEventListener("hashchange", function () {
      if (!navigating) reconcileLatest();
    });

    watchHistory();
    poll();
    return true;
  }

  if (start()) return;
  window.addEventListener("meiva-app-config", function onConfig() {
    window.removeEventListener("meiva-app-config", onConfig);
    start();
  });
})();
