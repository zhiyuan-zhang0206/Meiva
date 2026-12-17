"use client";

import { EyeOff } from "lucide-react";
import { useTranslations } from "next-intl";

import { useStore } from "@/lib/state/store";

import { SettingsSection, ToggleRow } from "./_rows";

export default function DisplayPanel() {
  const showHiddenLiveAgents = useStore((s) => s.showHiddenLiveAgents);
  const setShowHiddenLiveAgents = useStore((s) => s.setShowHiddenLiveAgents);
  const t = useTranslations("displaySettings");

  return (
    <div className="space-y-6">
      <SettingsSection id="display-sidebar" title={t("sidebar")}>
        <ToggleRow
          icon={EyeOff}
          label={t("showHiddenAgents")}
          description={t("showHiddenAgentsDesc")}
          value={showHiddenLiveAgents}
          onChange={setShowHiddenLiveAgents}
        />
      </SettingsSection>
    </div>
  );
}
