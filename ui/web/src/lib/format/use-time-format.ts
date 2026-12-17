"use client";

// meiva:note
// useTimeFormat binds the console's clock form to time.ts: the 24-hour clock drives every clock render, and a future instant takes the absolute date form through formatFuture, since a bare span ("in 23h") never says which day it lands on. The host keeps no viewer preferences, so both are the defaults.
// meiva:link ui/web/src/lib/format/docs/time.md

import { useMemo } from "react";

import {
  DEFAULT_CLOCK_FORMAT,
  formatAbsolute,
  formatShort,
  formatUpcoming,
  type ClockFormat,
  type FormatAbsoluteOptions,
  type FormatShortOptions,
  type FormatUpcomingOptions,
} from "./time";

export interface TimeFormat {
  clockFormat: ClockFormat;
  formatAbsolute: (
    iso: string,
    opts?: Omit<FormatAbsoluteOptions, "clockFormat">,
  ) => string;
  formatShort: (iso: string, opts?: Omit<FormatShortOptions, "clockFormat">) => string;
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
      formatAbsolute: (iso, opts = {}) => formatAbsolute(iso, { ...opts, clockFormat }),
      formatShort: (iso, opts = {}) => formatShort(iso, { ...opts, clockFormat }),
      formatUpcoming: (iso, now, opts = {}) =>
        formatUpcoming(iso, now, { ...opts, clockFormat }),
      formatFuture: (iso, now) => formatUpcoming(iso, now, { clockFormat }),
    }),
    [clockFormat],
  );
}
