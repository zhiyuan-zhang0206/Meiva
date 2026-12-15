"use client";

import {
  Activity,
  Bookmark,
  Calendar,
  CalendarClock,
  Clock,
  EyeOff,
  Layers,
  MessageSquareText,
  MoveHorizontal,
  Palette,
} from "lucide-react";
import { useQuery } from "@tanstack/react-query";
import { useTranslations } from "next-intl";

import { Spinner } from "@/components/ui/spinner";
import { groupedModels, isSuperseded } from "@/lib/contracts/models";
import { DEFAULT_DATE_FORMAT } from "@/lib/contracts/types";
import { cn } from "@/lib/format/utils";
import { useBreakpoint } from "@/lib/layout/breakpoint";
import { FLEX } from "@/lib/layout/layout";
import { normalizeThemeMode } from "@/lib/layout/theme-runtime";
import { readStoredSetting, useDebouncedSetting, useUserSettings } from "@/lib/state/use-user-settings";
import {
  TIMELINE_NARROW_BREAKPOINT_PX,
  TIMELINE_WIDTH_PX_DEFAULT,
  TIMELINE_WIDTH_PX_MAX,
  TIMELINE_WIDTH_PX_MIN,
  TIMELINE_WIDTH_PX_STEP,
} from "@/lib/timeline/timeline-width";
import { useStore } from "@/lib/state/store";
import { useApi, useFrozenChat } from "@/lib/transport/transport-context";

import { ModelPickerSection } from "./_model_picker";
import { RadioRow, SettingsSection, SliderRow, ToggleRow } from "./_rows";

export default function DisplayPanel() {
  const client = useApi();
  const live = useFrozenChat();
  const showHiddenLiveAgents = useStore((s) => s.showHiddenLiveAgents);
  const setShowHiddenLiveAgents = useStore((s) => s.setShowHiddenLiveAgents);
  const t = useTranslations("displaySettings");
  const { settings, setSetting, isLoading } = useUserSettings();
  const [widthPx, setWidthPx] = useDebouncedSetting<number>(
    "display.timeline_width_px",
    TIMELINE_WIDTH_PX_DEFAULT,
  );
  const { isNarrow } = useBreakpoint();

  const { data: modelsData } = useQuery({
    queryKey: ["models"],
    queryFn: () => client.getModels(),
    staleTime: Infinity,
  });

  if (isLoading) {
    return (
      <div className={cn("justify-center py-12", FLEX)}>
        <Spinner className="size-5" />
      </div>
    );
  }

  const hiddenModels: string[] = readStoredSetting<string[]>(settings["models.hidden"], []);
  // meiva:link ui/web/src/docs/frontend-components/creation-availability/model-presentation.md
  const hiddenProviders: string[] = readStoredSetting<string[]>(settings["models.hidden_providers"], []);
  const modelGroups = groupedModels(modelsData, (m) => !isSuperseded(modelsData, m));

  return (
    <div className="space-y-6">
      <SettingsSection id="display-sidebar" title={t("sidebar")}>
        <ToggleRow
          icon={EyeOff}
          label={t("showHiddenAgents")}
          description={t("showHiddenAgentsDesc")}
          value={live ? showHiddenLiveAgents : settings["display.show_hidden_agents"] === true}
          onChange={(value) => live ? setShowHiddenLiveAgents(value) : setSetting("display.show_hidden_agents", value)}
        />
      </SettingsSection>

      <SettingsSection id="display-composer" title={t("composer")}>
        <ToggleRow
          icon={MessageSquareText}
          label={t("replySuggestions")}
          description={t("replySuggestionsSummary")}
          value={settings["behavior.replySuggestions"] === true}
          onChange={(v) => setSetting("behavior.replySuggestions", v)}
        />
      </SettingsSection>

      <SettingsSection id="display-theme" title={t("theme")}>
        <RadioRow
          icon={Palette}
          label={t("appearance")}
          description={t("appearanceDescription")}
          options={[
            { value: "system", label: t("themeSystem") },
            { value: "light", label: t("themeLight") },
            { value: "dark", label: t("themeDark") },
          ]}
          value={normalizeThemeMode(settings["display.theme"])}
          onChange={(v) => setSetting("display.theme", normalizeThemeMode(v))}
        />
      </SettingsSection>

      <SettingsSection id="display-features" title={t("features")}>
        <ToggleRow
          icon={Bookmark}
          label={t("reloadReadingRestore")}
          description={t("reloadReadingRestoreDesc")}
          value={readStoredSetting(settings["feature.reloadReadingRestore"], true)}
          onChange={(v) => setSetting("feature.reloadReadingRestore", v)}
        />
      </SettingsSection>

      <SettingsSection id="display-timestamps" title={t("timestamps")}>
        <ToggleRow
          icon={CalendarClock}
          label={t("showWeekday")}
          description={t("showWeekdayDesc")}
          value={settings["display.show_timestamp_weekday"] === true}
          onChange={(v) => setSetting("display.show_timestamp_weekday", v)}
        />
        <RadioRow
          icon={Clock}
          label={t("clockFormat")}
          description={t("clockFormatDesc")}
          options={[
            { value: "24h", label: t("clock24") },
            { value: "12h", label: t("clock12") },
          ]}
          value={settings["display.clock_format"] === "12h" ? "12h" : "24h"}
          onChange={(v) => setSetting("display.clock_format", v)}
        />
        <RadioRow
          icon={Calendar}
          label={t("dateFormat")}
          description={t("dateFormatDesc")}
          options={[
            { value: "relative", label: t("relative") },
            { value: "absolute", label: t("absolute") },
          ]}
          value={readStoredSetting(settings["display.date_format"], DEFAULT_DATE_FORMAT)}
          onChange={(v) => setSetting("display.date_format", v)}
        />
      </SettingsSection>

      <SettingsSection id="display-timeline" title={t("timeline")}>
        <ToggleRow
          icon={Layers}
          label={t("expandWorkingBlock")}
          description={t("expandWorkingBlockDesc")}
          value={settings["display.expand_working_block"] === true}
          onChange={(v) => setSetting("display.expand_working_block", v)}
        />
        <SliderRow
          icon={MoveHorizontal}
          label={t("timelineMaxWidth")}
          description={t("timelineMaxWidthDesc", {
            min: TIMELINE_WIDTH_PX_MIN,
            max: TIMELINE_WIDTH_PX_MAX,
            breakpoint: TIMELINE_NARROW_BREAKPOINT_PX,
            def: TIMELINE_WIDTH_PX_DEFAULT,
          })}
          min={TIMELINE_WIDTH_PX_MIN}
          max={TIMELINE_WIDTH_PX_MAX}
          step={TIMELINE_WIDTH_PX_STEP}
          value={widthPx}
          onChange={setWidthPx}
          format={(v) => `${v}px`}
          disabled={isNarrow}
        />
      </SettingsSection>

      <SettingsSection id="display-realtime" title={t("connection")}>
        <ToggleRow
          icon={Activity}
          label={t("singleRealtimeConnection")}
          description={t("singleRealtimeConnectionDesc")}
          value={settings["web.sseSingleStream"] === true}
          onChange={(v) => setSetting("web.sseSingleStream", v)}
        />
      </SettingsSection>

      <SettingsSection id="display-model-picker" title={t("modelPicker")}>
        <ModelPickerSection
          groups={modelGroups}
          models={modelsData?.models}
          hiddenModels={hiddenModels}
          hiddenProviders={hiddenProviders}
          onToggleModel={(modelName, on) =>
            setSetting(
              "models.hidden",
              on ? hiddenModels.filter((m) => m !== modelName) : [...hiddenModels, modelName],
            )
          }
          onToggleProvider={(provider, on) =>
            setSetting(
              "models.hidden_providers",
              on
                ? hiddenProviders.filter((p) => p !== provider)
                : [...hiddenProviders, provider],
            )
          }
        />
      </SettingsSection>
    </div>
  );
}
