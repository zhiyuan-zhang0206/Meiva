"use client";

// meiva:note
// useTimeFormat binds the console's clock form to time.ts: the 24-hour clock drives every clock render, and a future instant takes the absolute date form through formatFuture, since a bare span ("in 23h") never says which day it lands on. The host keeps no viewer preferences, so both are the defaults.
// meiva:link ui/web/src/lib/format/docs/time.md

import { useMemo } from "react";

import {
  DEFAULT_CLOCK_FORMAT,
  formatAbsolute,
  formatUpcoming,
  type ClockFormat,
  type FormatUpcomingOptions,
} from "./time";

export interface TimeFormat {
  clockFormat: ClockFormat;
  formatAbsolute: (iso: string) => string;
  formatUpcoming: (
    iso: string | Date,
    now: Date,
    opts?: Omit<FormatUpcomingOptions, "clockFormat">,
  ) => string;
  formatFuture: (iso: string, now: Date) => string;
}

export function useTimeFormat(): TimeFormat {
  const clockFormat: ClockFormat = DEFAULT_CLOCK_FORMAT;

  return useMemo(
    () => ({
      clockFormat,
      formatAbsolute: (iso) => formatAbsolute(iso, { clockFormat }),
      formatUpcoming: (iso, now, opts = {}) =>
        formatUpcoming(iso, now, { ...opts, clockFormat }),
      formatFuture: (iso, now) => formatUpcoming(iso, now, { clockFormat }),
    }),
    [clockFormat],
  );
}
