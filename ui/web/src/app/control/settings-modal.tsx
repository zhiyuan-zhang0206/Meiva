"use client";

import * as DialogPrimitive from "@radix-ui/react-dialog";
import {
  Activity,
  CalendarClock,
  CircleHelp,
  Cpu,
  Plug,
  Puzzle,
  Settings2,
  SlidersHorizontal,
  Sparkles,
  X,
} from "lucide-react";
import { useTranslations } from "next-intl";
import { usePathname, useRouter } from "next/navigation";
import { useCallback, useEffect, useState } from "react";
import type { ComponentProps, ComponentType } from "react";

import ConfigEditor from "./config/editor";
import DisplaySettingsPage from "./display/page";
import { GuidePanel } from "./guide/page";
import { McpInventory, PluginsInventory } from "./inventory/page";
import { SchedulesPanel } from "./schedules/page";
import SkillsPage from "./skills/page";
import StatusPanel from "./status/page";
import { PluginNavList } from "@/components/plugins/plugin-nav";
import { AppSettingsEntry, useAppBridge } from "@/components/app/app-settings";
import { ScrollArea } from "@/components/ui/scroll-area";
import { cn } from "@/lib/format/utils";
import { FLEX, FLEX_1, FLEX_COL, MIN_H_0, MIN_W_0, OVERFLOW_HIDDEN } from "@/lib/layout/layout";
import { useStore } from "@/lib/state/store";
import { CONTROL_SCROLL_ID } from "./sections";
import { ControlSection } from "./section";
import { useSettledAnchorScroll } from "./anchor/anchor-scroll";

export const SETTINGS_PANELS = [
  { id: "config", icon: Settings2, group: "preferences" },
  { id: "schedules", icon: CalendarClock, group: "manage" },
  { id: "skills", icon: Sparkles, group: "manage" },
  { id: "plugins", icon: Puzzle, group: "manage" },
  { id: "mcp", icon: Plug, group: "manage" },
  { id: "status", icon: Activity, group: "system" },
  { id: "advanced", icon: SlidersHorizontal, group: "system" },
  { id: "guide", icon: CircleHelp, group: "system" },
  { id: "app", icon: Cpu, group: "system" },
] as const;

export type SettingsPanelId = (typeof SETTINGS_PANELS)[number]["id"];

const SETTINGS_GROUPS = ["preferences", "manage", "system"] as const;

export function panelFor(anchor: string): SettingsPanelId {
  const match = SETTINGS_PANELS.find((panel) => panel.id === anchor);
  if (match) return match.id;
  if (
    anchor === "status-services" ||
    anchor === "status-gateway" ||
    anchor === "ops" ||
    anchor.startsWith("ops-") ||
    anchor === "run-timeline"
  ) {
    return "status";
  }
  if (
    anchor === "config-default-model" ||
    ["config-communication", "display-sidebar", "display-composer", "display-theme"].includes(anchor)
  ) {
    return "config";
  }
  if (anchor.startsWith("config-")) return "advanced";
  if (
    anchor === "machines" ||
    anchor === "display" ||
    anchor.startsWith("display-") ||
    anchor.startsWith("advanced-")
  ) {
    return "advanced";
  }
  return "config";
}

export interface SettingsPanelSlots {
  Guide: ComponentType<ComponentProps<typeof GuidePanel>>;
  Config: ComponentType<ComponentProps<typeof ConfigEditor>>;
  Display: ComponentType<ComponentProps<typeof DisplaySettingsPage>>;
  Plugins: ComponentType<ComponentProps<typeof PluginsInventory>>;
  Mcp: ComponentType<ComponentProps<typeof McpInventory>>;
  Skills: ComponentType<ComponentProps<typeof SkillsPage>>;
  Schedules: ComponentType<ComponentProps<typeof SchedulesPanel>>;
  Status: ComponentType<ComponentProps<typeof StatusPanel>>;
}

export interface SettingsModalProps extends SettingsPanelSlots {
  open: boolean;
  initialAnchor: string;
  scheduleId: number | null;
  onOpenChange: (open: boolean) => void;
  onDone: () => void;
}

// meiva:link ui/web/src/docs/frontend-components/control-page-load.md
export function SettingsModal({
  open,
  initialAnchor,
  scheduleId,
  onOpenChange,
  onDone,
  Guide,
  Config,
  Display,
  Plugins,
  Mcp,
  Skills,
  Schedules,
  Status,
}: SettingsModalProps) {
  const t = useTranslations("control");
  const tCommon = useTranslations("common");
  return (
    <DialogPrimitive.Root open={open} onOpenChange={onOpenChange}>
      <DialogPrimitive.Portal>
        <DialogPrimitive.Overlay
          data-slot="settings-modal-overlay"
          className="fixed inset-0 z-50 bg-black/50 backdrop-blur-[1px] data-[state=open]:animate-in data-[state=closed]:animate-out data-[state=closed]:fade-out-0 data-[state=open]:fade-in-0"
        />
        <DialogPrimitive.Content
          data-slot="settings-modal-content"
          data-testid="settings-modal"
          className={cn(
            "fixed inset-0 z-50 h-[var(--visual-viewport-height,100dvh)] w-[var(--visual-viewport-width,100vw)] bg-background text-foreground outline-none pt-[env(safe-area-inset-top)] pb-[env(safe-area-inset-bottom)]",
            "md:inset-auto md:top-1/2 md:left-1/2 md:h-[min(86vh,760px)] md:w-[min(92vw,1040px)] md:max-w-5xl md:-translate-x-1/2 md:-translate-y-1/2 md:rounded-xl md:border md:border-border md:pt-0 md:pb-0 md:shadow-2xl",
            "duration-150 data-[state=open]:animate-in data-[state=closed]:animate-out data-[state=closed]:fade-out-0 data-[state=open]:fade-in-0 md:data-[state=closed]:zoom-out-95 md:data-[state=open]:zoom-in-95",
            FLEX,
            FLEX_COL,
            OVERFLOW_HIDDEN,
          )}
        >
          <header className={cn("shrink-0 items-center justify-between border-b border-border px-5 py-3", FLEX)}>
            <DialogPrimitive.Title className="text-sm font-semibold">
              {t("title")}
            </DialogPrimitive.Title>
            <DialogPrimitive.Description className="sr-only">
              {t("modalDescription")}
            </DialogPrimitive.Description>
            <DialogPrimitive.Close
              aria-label={tCommon("close")}
              className="rounded-md p-1.5 -mr-1.5 text-muted-foreground transition-colors hover:bg-muted hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            >
              <X className="size-4" aria-hidden />
            </DialogPrimitive.Close>
          </header>
          {open && (
            <SettingsModalBody
              key={`${initialAnchor}:${scheduleId ?? ""}`}
              initialAnchor={initialAnchor}
              scheduleId={scheduleId}
              onDone={onDone}
              Guide={Guide}
              Config={Config}
              Display={Display}
              Plugins={Plugins}
              Mcp={Mcp}
              Skills={Skills}
              Schedules={Schedules}
              Status={Status}
            />
          )}
        </DialogPrimitive.Content>
      </DialogPrimitive.Portal>
    </DialogPrimitive.Root>
  );
}

function SettingsModalBody({
  initialAnchor,
  scheduleId,
  onDone,
  Guide,
  Config,
  Display,
  Plugins,
  Mcp,
  Skills,
  Schedules,
  Status,
}: Omit<SettingsModalProps, "open" | "onOpenChange">) {
  const t = useTranslations("control");
  const ts = useTranslations("control.sections");
  const appBridge = useAppBridge();
  const [anchor, setAnchor] = useState(initialAnchor.length > 0 ? initialAnchor : "config");
  const active = panelFor(anchor);
  const advancedView =
    anchor === "machines" || anchor === "advanced-resources"
      ? "resources"
      : anchor === "display" || anchor.startsWith("display-") || anchor === "advanced-display"
        ? "display"
        : "agent";
  const panels = SETTINGS_PANELS.filter((panel) => panel.id !== "app" || appBridge);
  useSettledAnchorScroll(CONTROL_SCROLL_ID, anchor);

  const select = (id: SettingsPanelId | "advanced-resources" | "advanced-display") => {
    setAnchor(id);
    document.getElementById(CONTROL_SCROLL_ID)?.scrollTo({ top: 0 });
  };

  const label = (id: SettingsPanelId) =>
    id === "config" ? t("general") : id === "advanced" ? t("advanced") : ts(id);
  const description =
    active === "config"
      ? t("generalDescription")
      : active === "advanced"
        ? t("advancedDescription")
        : active === "schedules"
          ? t("schedulesDescription")
          : active === "status"
            ? t("statusDescription")
            : undefined;

  return (
    <div className={cn("md:flex-row", FLEX, FLEX_COL, FLEX_1, MIN_H_0, OVERFLOW_HIDDEN)}>
      <nav
        aria-label={t("navigation")}
        className="shrink-0 border-b border-border bg-muted/15 md:w-52 md:border-b-0 md:border-r"
      >
        <ScrollArea className="md:h-full" showHorizontalScrollbar>
          <div className={cn(FLEX, "w-max min-w-full gap-1 p-3 md:block md:w-auto md:space-y-4")}>
            {SETTINGS_GROUPS.map((group) => (
              <div key={group} className={cn(FLEX, "gap-1 md:block md:space-y-0.5")}>
                <p className="hidden px-3 pb-1 text-[11px] font-medium uppercase tracking-wider text-muted-foreground md:block">
                  {t(group)}
                </p>
                {panels
                  .filter((panel) => panel.group === group)
                  .map(({ id, icon: Icon }) => (
                    <button
                      key={id}
                      type="button"
                      onClick={() => select(id)}
                      aria-current={active === id ? "page" : undefined}
                      className={cn(
                        FLEX,
                        "shrink-0 items-center gap-2.5 rounded-md px-3 py-1.5 text-left text-sm transition-colors md:w-full",
                        active === id
                          ? "bg-accent font-medium text-accent-foreground"
                          : "text-muted-foreground hover:bg-muted hover:text-foreground",
                      )}
                    >
                      <Icon className="size-4 shrink-0" aria-hidden />
                      {label(id)}
                    </button>
                  ))}
              </div>
            ))}
          </div>
        </ScrollArea>
      </nav>
      <ScrollArea
        viewportId={CONTROL_SCROLL_ID}
        className={cn(FLEX_1, MIN_H_0, MIN_W_0)}
        viewportClassName="overflow-x-hidden"
      >
        <div className={cn("mx-auto max-w-4xl px-5 py-6 md:px-8", MIN_W_0)}>
          <ControlSection key={active} id={active} label={label(active)} description={description}>
            {active === "config" && (
              <div className="space-y-8">
                <Config mode="general" />
                <Display mode="general" />
              </div>
            )}
            {active === "advanced" && (
              <div className="space-y-6">
                <nav
                  aria-label={t("advancedSections")}
                  className={cn(FLEX, "flex-wrap gap-1 border-b border-border pb-3")}
                >
                  {(
                    [
                      ["agent", "advanced", "agentSettings"],
                      ["resources", "advanced-resources", "resourcesServices"],
                      ["display", "advanced-display", "interfaceDetails"],
                    ] as const
                  ).map(([view, target, key]) => (
                    <button
                      key={view}
                      type="button"
                      aria-current={advancedView === view ? "page" : undefined}
                      aria-controls={`advanced-panel-${view}`}
                      id={`advanced-tab-${view}`}
                      onClick={() => select(target)}
                      className={cn(
                        "rounded-md px-3 py-1.5 text-sm",
                        advancedView === view
                          ? "bg-accent font-medium"
                          : "text-muted-foreground hover:bg-muted",
                      )}
                    >
                      {t(key)}
                    </button>
                  ))}
                </nav>
                <div
                  role="region"
                  id={`advanced-panel-${advancedView}`}
                  aria-labelledby={`advanced-tab-${advancedView}`}
                >
                  {advancedView === "agent" && <Config key="agent" mode="advanced" />}
                  {advancedView === "resources" && <Config key="resources" mode="machines" />}
                  {advancedView === "display" && <Display mode="advanced" />}
                </div>
              </div>
            )}
            {active === "schedules" && (
              <Schedules focusedScheduleId={scheduleId} onDone={onDone} />
            )}
            {active === "skills" && <Skills />}
            {active === "plugins" && (
              <>
                <Plugins />
                <PluginNavList location="settings" />
              </>
            )}
            {active === "mcp" && <Mcp />}
            {active === "status" && <Status />}
            {active === "guide" && <Guide onDone={onDone} />}
            {active === "app" && appBridge && <AppSettingsEntry bridge={appBridge} />}
          </ControlSection>
          {active === "config" && (
            <div className="mt-8 border-t border-border pt-5">
              <button
                type="button"
                onClick={() => select("advanced")}
                className="text-sm text-muted-foreground hover:text-foreground"
              >
                {t("moreSettings")} →
              </button>
            </div>
          )}
        </div>
      </ScrollArea>
    </div>
  );
}

// meiva:link ui/web/src/docs/frontend-components/control-page-load.md
export function SettingsModalHost() {
  const pathname = usePathname();
  const router = useRouter();
  const pushHome = useCallback(() => {
    router.push("/");
  }, [router]);
  return (
    <SettingsModalHostView
      pathname={pathname}
      pushHome={pushHome}
      Guide={GuidePanel}
      Config={ConfigEditor}
      Display={DisplaySettingsPage}
      Plugins={PluginsInventory}
      Mcp={McpInventory}
      Skills={SkillsPage}
      Schedules={SchedulesPanel}
      Status={StatusPanel}
    />
  );
}

export function SettingsModalHostView({
  pathname,
  pushHome,
  ...slots
}: SettingsPanelSlots & {
  pathname: string;
  pushHome: () => void;
}) {
  const settingsModal = useStore((s) => s.settingsModal);
  const closeSettingsModal = useStore((s) => s.closeSettingsModal);
  const toggleSettingsModal = useStore((s) => s.toggleSettingsModal);

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (
        !event.defaultPrevented &&
        (event.metaKey || event.ctrlKey) &&
        !event.altKey &&
        !event.shiftKey &&
        event.key === ","
      ) {
        event.preventDefault();
        toggleSettingsModal();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [toggleSettingsModal]);

  const handleOpenChange = useCallback(
    (nextOpen: boolean) => {
      if (!nextOpen) closeSettingsModal();
    },
    [closeSettingsModal],
  );

  const handleDone = useCallback(() => {
    closeSettingsModal();
    if (pathname !== "/") {
      pushHome();
    }
  }, [closeSettingsModal, pathname, pushHome]);

  return (
    <SettingsModal
      open={settingsModal.open}
      initialAnchor={settingsModal.anchor}
      scheduleId={settingsModal.scheduleId}
      onOpenChange={handleOpenChange}
      onDone={handleDone}
      {...slots}
    />
  );
}
