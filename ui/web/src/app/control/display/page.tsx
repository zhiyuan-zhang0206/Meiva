"use client";

// meiva:note
// General exposes everyday preferences; Advanced keeps display details and operational
// controls. The standalone legacy route retains the complete editor. All views use the
// same persisted user settings and retain the existing save and failure behavior.

import {
  Activity,
  EyeOff,
  Bookmark,
  Calendar,
  CalendarClock,
  Clock,
  Layers,
  MessageSquareText,
  MoveHorizontal,
  Palette,
} from "lucide-react";
import { Spinner } from "@/components/ui/spinner";
import { cn } from "@/lib/format/utils";
import { useQuery } from "@tanstack/react-query";
import { useTranslations } from "next-intl";

import { DEFAULT_DATE_FORMAT } from "@/lib/contracts/types";
import { groupedModels, isSuperseded } from "@/lib/contracts/models";
import { useBreakpoint } from "@/lib/layout/breakpoint";
import {
  TIMELINE_NARROW_BREAKPOINT_PX,
  TIMELINE_WIDTH_PX_DEFAULT,
  TIMELINE_WIDTH_PX_MAX,
  TIMELINE_WIDTH_PX_MIN,
  TIMELINE_WIDTH_PX_STEP,
} from "@/lib/timeline/timeline-width";
import { themePackId, useThemePacks } from "@/lib/plugins/use-theme-packs";
import { normalizeThemeMode } from "@/lib/layout/theme-runtime";
import { readStoredSetting, useDebouncedSetting, useUserSettings } from "@/lib/state/use-user-settings";
import { FLEX } from "@/lib/layout/layout";
import { ModelPickerSection } from "./_model_picker";
import { RadioRow, SettingsSection, SliderRow, ToggleRow } from "./_rows";
import { useApi } from "@/lib/transport/transport-context";

export default function DisplaySettingsPage({ mode = "all" }: { mode?: "general" | "advanced" | "all" }) {
  const general = mode !== "advanced";
  const advanced = mode !== "general";
  const client = useApi();
  const t = useTranslations("displaySettings");
  const { settings, setSetting, isLoading } = useUserSettings();
  const [widthPx, setWidthPx] = useDebouncedSetting<number>(
    "display.timeline_width_px",
    TIMELINE_WIDTH_PX_DEFAULT,
  );
  // an earlier Task: the width ratio is a desktop concept — on narrow viewports
  // (below md, phones) the timeline is full-width and the setting is inert,
  // so the slider is disabled here rather than promising an effect it won't
  // have. Same 768px boundary the layout itself uses.
  const { isNarrow } = useBreakpoint();

  // Skins contributed by the cluster's enabled plugins. Must be called
  // unconditionally (before any early return) — React hook rules.
  const { packs: themePacks } = useThemePacks();

  // Fetch models for the model picker visibility section.
  // Must be called unconditionally (before any early return) — React hook rules.
  const { data: modelsData } = useQuery({
    queryKey: ["models"],
    queryFn: () => client.getModels(),
    staleTime: Infinity,
    enabled: advanced,
  });

  if (isLoading) {
    return (
      <div className={cn("justify-center py-12", FLEX)}>
        <Spinner className="size-5" />
      </div>
    );
  }

  const hiddenModels: string[] = readStoredSetting<string[]>(settings["models.hidden"], []);
  // meiva:note
  // A provider switch turns its whole family off without touching the per-model
  // rows: the models keep the state the user gave them, and while the provider is
  // off those rows are not editable (user 2026-10-20). The spawn picker reads the
  // same two lists, so an off provider contributes no models there either.
  // meiva:link ui/web/src/docs/frontend-components/creation-availability/model-presentation.md
  const hiddenProviders: string[] = readStoredSetting<string[]>(settings["models.hidden_providers"], []);
  // meiva:note
  // A superseded model is not a toggle: the spawn picker already refuses it, so a
  // switch here would change nothing a spawn would read (user 2026-10-20: entries
  // that occupy space and do nothing). It is dropped from the list rather than
  // shown disabled with an explanation.
  // meiva:link ui/web/src/docs/frontend-components/creation-availability/model-presentation.md
  const modelGroups = groupedModels(modelsData, (m) => !isSuperseded(modelsData, m));

  return (
    <div className="space-y-6">
      {general && (
        <SettingsSection id="display-sidebar" title={t("sidebar")}>
          <ToggleRow
            icon={EyeOff}
            label={t("showHiddenAgents")}
            description={t("showHiddenAgentsDesc")}
            value={settings["display.show_hidden_agents"] === true}
            onChange={(value) => setSetting("display.show_hidden_agents", value)}
          />
        </SettingsSection>
      )}

      {general && (
      <SettingsSection id="display-composer" title={t("composer")}>
        <ToggleRow
          icon={MessageSquareText}
          label={t("replySuggestions")}
          description={t("replySuggestionsSummary")}
          value={settings["behavior.replySuggestions"] === true}
          onChange={(v) => setSetting("behavior.replySuggestions", v)}
        />
      </SettingsSection>
      )}

      {general && (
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
          {themePacks.length > 0 && (
            <RadioRow
              icon={Palette}
              label={t("skin")}
              description={t("themeDescription")}
              options={[
                { value: "", label: t("defaultSkin") },
                ...themePacks.map((p) => ({
                  value: themePackId(p),
                  label: t(p.dark_tokens ? "pluginSkin" : "pluginSkinLightOnly", { name: p.name, plugin: p.plugin }),
                })),
              ]}
              value={readStoredSetting(settings["display.theme_pack"], "")}
              onChange={(v) => setSetting("display.theme_pack", v === "" ? null : v)}
            />
          )}
        </SettingsSection>
      )}

      {advanced && (
      <SettingsSection id="display-features" title={t("features")}>
        <ToggleRow
          icon={Bookmark}
          label={t("reloadReadingRestore")}
          description={t("reloadReadingRestoreDesc")}
          value={readStoredSetting(settings["feature.reloadReadingRestore"], true)}
          onChange={(v) => setSetting("feature.reloadReadingRestore", v)}
        />
      </SettingsSection>
      )}

      {advanced && (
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
      )}

      {advanced && (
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
      )}




      {advanced && (
      <SettingsSection id="display-realtime" title={t("connection")}>
        <ToggleRow
          icon={Activity}
          label={t("singleRealtimeConnection")}
          description={t("singleRealtimeConnectionDesc")}
          value={settings["web.sseSingleStream"] === true}
          onChange={(v) => setSetting("web.sseSingleStream", v)}
        />
      </SettingsSection>
      )}

      {advanced && (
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
      )}
    </div>
  );
}
