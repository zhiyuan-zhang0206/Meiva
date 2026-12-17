// meiva:note
// Whether the right-hand panel fills the page. The file on show and its tabs belong to the live
// conversation's address, not to this store.
"use client";

import { create } from "zustand";

export interface WorkspaceFileStore {
  maximized: boolean;
  setMaximized: (maximized: boolean) => void;
}

export const useWorkspaceFileStore = create<WorkspaceFileStore>((set) => ({
  maximized: false,
  setMaximized: (maximized) => set({ maximized }),
}));
