/** One row of the sidebar status panel (label, value, optional detail and reset deadlines). */
export interface StatusCard {
  key: string;
  label: string;
  value: string | null;
  status: "ok" | "warn" | "error" | null;
  detail: string | null;
  updatedAt: string | null;
  resets: { label: string; resets_at: string }[];
  stale: boolean;
}
