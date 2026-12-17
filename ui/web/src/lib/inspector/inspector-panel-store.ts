"use client";

import { useStore } from "../state/store";

export interface InspectorWindowState {
  inspectorHours: number | null;
  setInspectorHours: (hours: number | null) => void;
}

export function useInspectorHours(): InspectorWindowState {
  const inspectorHours = useStore((s) => s.inspectorHours);
  const setInspectorHours = useStore((s) => s.setInspectorHours);
  return { inspectorHours, setInspectorHours };
}
