"use client";

import { Paperclip } from "lucide-react";
import { useRef, useCallback } from "react";

import { cn } from "@/lib/format/utils";
import { ICON_SIZE_CLASS } from "@/lib/layout/layout";

interface Props {
  enabled: boolean;
  onUpload: (files: File[]) => Promise<void>;
}

// meiva:note
// The picker hands the chosen files to the composer, which stages each one and shows its own
// progress in the attachment strip.
export function UploadButton({ enabled, onUpload }: Props) {
  const inputRef = useRef<HTMLInputElement>(null);

  const handleClick = useCallback(() => {
    inputRef.current?.click();
  }, []);

  const handleChange = useCallback(
    (e: React.ChangeEvent<HTMLInputElement>) => {
      const files = e.target.files;
      if (files && files.length > 0) {
        void onUpload(Array.from(files));
        e.target.value = "";
      }
    },
    [onUpload],
  );

  return (
    <>
      <input
        ref={inputRef}
        type="file"
        multiple
        className="sr-only"
        onChange={handleChange}
        disabled={!enabled}
      />
      <button
        type="button"
        aria-label="Upload file"
        onClick={handleClick}
        disabled={!enabled}
        className={cn(
          "inline-flex size-9 shrink-0 items-center justify-center rounded-full transition-colors",
          "disabled:pointer-events-none disabled:opacity-30",
          "text-muted-foreground hover:bg-accent hover:text-foreground",
        )}
      >
        <Paperclip className={ICON_SIZE_CLASS} />
      </button>
    </>
  );
}
