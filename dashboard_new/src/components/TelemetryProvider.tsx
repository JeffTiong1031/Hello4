"use client";

import { useTelemetry } from "@/hooks/useTelemetry";
import { useReasoningGenerator } from "@/hooks/useReasoningGenerator";

export default function TelemetryProvider() {
  useTelemetry();
  useReasoningGenerator();
  return null;
}
