// Copyright (C) 2026 Intel Corporation
// SPDX-License-Identifier: Apache-2.0
"use client";

import { ReactNode } from "react";
import { Info } from "lucide-react";

/** An ⓘ that shows `children` while hovered or focused (keyboard users tab to it). */
export default function InfoTip({ children }: { children: ReactNode }) {
  return (
    <span className="group relative ml-1 inline-flex align-middle">
      <button type="button" aria-label="More information"
        className="text-muted-foreground hover:text-foreground focus:text-foreground focus:outline-none">
        <Info size={14} />
      </button>
      <span role="tooltip"
        className="pointer-events-none absolute left-0 top-5 z-20 hidden w-72 rounded-md border border-border bg-background p-2 text-xs font-normal leading-snug text-foreground shadow-md group-hover:block group-focus-within:block">
        {children}
      </span>
    </span>
  );
}
