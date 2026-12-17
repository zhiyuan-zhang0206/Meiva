"use client";

// meiva:note
// Row primitives for the Display settings page.
// The page composes sections; this module owns their presentational rows.

import { Switch } from "@/components/ui/switch";
import { FLEX, MIN_W_0 } from "@/lib/layout/layout";
import { cn } from "@/lib/format/utils";

// ── Setting row components ──

export function ToggleRow({
  icon: Icon,
  label,
  description,
  value,
  disabled = false,
  onChange,
}: {
  icon: React.ComponentType<{ className?: string }>;
  label: string;
  description: React.ReactNode;
  value: boolean;
  disabled?: boolean;
  onChange: (v: boolean) => void;
}) {
  return (
    // items-center: the switch stays vertically centered even when the label +
    // description wrap to multiple lines.
    <div className={cn("items-center justify-between gap-4 px-3 py-2.5", FLEX)}>
      <div className={cn("gap-3", FLEX, MIN_W_0)}>
        <Icon className="size-4 mt-0.5 shrink-0 text-muted-foreground" />
        <div className={cn(MIN_W_0)}>
          <div className="text-sm font-medium">{label}</div>
          <div className="text-xs text-muted-foreground mt-0.5 [overflow-wrap:anywhere]">{description}</div>
        </div>
      </div>
      <Switch
        checked={value}
        onCheckedChange={onChange}
        disabled={disabled}
        aria-label={label}
      />
    </div>
  );
}

// ── Section wrapper ──

// `id` is the group's URL anchor inside the settings modal.
export function SettingsSection({
  id,
  title,
  children,
}: {
  id: string;
  title: string;
  children: React.ReactNode;
}) {
  return (
    <div id={id} className="scroll-mt-4">
      <h3 className="text-sm font-semibold text-muted-foreground mb-2">{title}</h3>
      <div className="rounded-md border border-border divide-y divide-border">
        {children}
      </div>
    </div>
  );
}
