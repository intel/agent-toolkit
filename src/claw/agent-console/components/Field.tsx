// Copyright (C) 2025-2026 Intel Corporation
// SPDX-License-Identifier: Apache-2.0
"use client";

import { ReactNode } from "react";
import { Label } from "@/components/ui/label";
import InfoTip from "@/components/InfoTip";

// Label + optional hint wrapper for form fields: the hint, what may be entered, shows on the
// label's ⓘ. Keeps spacing/typography consistent so pages don't hand-roll styles per field.
export default function Field({
  label,
  hint,
  htmlFor,
  children,
}: {
  label: string;
  hint?: ReactNode;
  htmlFor?: string;
  children: ReactNode;
}) {
  return (
    <div className="mb-4">
      <Label htmlFor={htmlFor}>{label}</Label>
      {hint && <InfoTip>{hint}</InfoTip>}
      {children}
    </div>
  );
}
