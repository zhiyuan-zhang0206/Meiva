// The catalog is one JSON file per namespace; a new namespace is a new file plus its line here.
// `messages-layout.test.ts` pins that every file in this directory is listed, in the catalog.

import agentRow from "./agents/agentRow.json";
import common from "./interface/common.json";
import control from "./operations/control.json";
import displaySettings from "./interface/displaySettings.json";
import insights from "./operations/insights.json";
import toUser from "./interface/toUser.json";
import inspector from "./interface/inspector.json";
import login from "./interface/login.json";
import markers from "./agents/markers.json";
import nav from "./interface/nav.json";
import node from "./interface/node.json";
import questionDetail from "./interface/questionDetail.json";
import pendingStrip from "./agents/pendingStrip.json";
import schedules from "./operations/schedules.json";
import sidebar from "./agents/sidebar.json";
import timeline from "./agents/timeline.json";

const messages = {
  agentRow,
  common,
  control,
  displaySettings,
  insights,
  inspector,
  toUser,
  login,
  markers,
  nav,
  node,
  questionDetail,
  pendingStrip,
  schedules,
  sidebar,
  timeline,
};

export default messages;
