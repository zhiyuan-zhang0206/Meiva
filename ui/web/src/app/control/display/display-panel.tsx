"use client";

import { EyeOff } from "lucide-react";

import { useStore } from "@/lib/state/store";

import { SettingsSection, ToggleRow } from "./_rows";

export default function DisplayPanel() {
  const showHiddenLiveAgents = useStore((s) => s.showHiddenLiveAgents);
  const setShowHiddenLiveAgents = useStore((s) => s.setShowHiddenLiveAgents);

  return (
    <div className="space-y-6">
      <SettingsSection id="display-sidebar" title={"Sidebar"}>
        <ToggleRow
          icon={EyeOff}
          label={"Show hidden agents"}
          description={"Include hidden agents in the sidebar."}
          value={showHiddenLiveAgents}
          onChange={setShowHiddenLiveAgents}
        />
      </SettingsSection>
    </div>
  );
}
