// meiva:note
// How the right-hand panel is laid out: whether it fills the page, and whether the file tree stands
// beside the file on show. The file on show and its tabs belong to the live conversation's address,
// not to this store.
"use client";

import { create } from "zustand";

export interface WorkspaceFileStore {
  maximized: boolean;
  setMaximized: (maximized: boolean) => void;
  treeOpen: boolean;
  setTreeOpen: (treeOpen: boolean) => void;
}

export const useWorkspaceFileStore = create<WorkspaceFileStore>((set) => ({
  maximized: false,
  setMaximized: (maximized) => set({ maximized }),
  treeOpen: false,
  setTreeOpen: (treeOpen) => set({ treeOpen }),
}));
