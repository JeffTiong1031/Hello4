"use client";

import { useSwarmStore, Drone, DroneStatusOverride } from "@/store/useSwarmStore";
import { BatteryCharging, ChevronRight, ChevronLeft } from "lucide-react";
import { useState } from "react";

export default function RightSidebar() {
  const [isOpen, setIsOpen] = useState(true);
  const { drones, viewMode, mission } = useSwarmStore();
  const overrides = mission.droneStatusOverrides ?? {};

  if (viewMode === 'AI_COMMANDER') {
    return null;
  }

  return (
    <>
      <button
        onClick={() => setIsOpen(true)}
        className={`fixed right-0 top-1/2 -translate-y-1/2 bg-white/30 backdrop-blur-md p-2 rounded-l-md shadow-md z-40 pointer-events-auto transition-transform duration-500 ease-[cubic-bezier(0.22,1,0.36,1)] ${isOpen ? 'translate-x-full' : 'translate-x-0'}`}
      >
        <ChevronLeft className="w-5 h-5 text-slate-800 [text-shadow:_0_1px_3px_rgb(255_255_255)]" />
      </button>

      <div className={`fixed right-0 top-0 h-full w-[380px] z-50 flex flex-col transition-transform duration-500 ease-[cubic-bezier(0.22,1,0.36,1)] pointer-events-auto ${isOpen ? 'translate-x-0' : 'translate-x-full'}`}
        onWheel={(e) => e.stopPropagation()}
        onPointerDown={(e) => e.stopPropagation()}
      >
        {/* Seamless Glass Background Mask */}
        <div className="absolute inset-0 -z-10 bg-gradient-to-r from-white/5 to-white/30 backdrop-blur-xl [mask-image:linear-gradient(to_right,transparent,black_40px)]" />

        <div className="shrink-0 px-5 pt-5 pb-3">
          <div className="flex items-start justify-between gap-3">
            <div>
              <h2 className="text-[16px] font-extrabold text-[#112a46] leading-tight tracking-tight">
                DRONE STATUS ARRAY
              </h2>
              <p className="text-[10px] font-bold text-[#0284c7] tracking-wider uppercase mt-0.5">
                Per-Drone Telemetry
              </p>
            </div>
            <button
              onClick={() => setIsOpen(false)}
              className="text-slate-800 [text-shadow:_0_1px_3px_rgb(255_255_255)] hover:text-slate-900 bg-white/40 hover:bg-white/70 p-1.5 rounded-md shadow-sm backdrop-blur-md transition-all"
              aria-label="Collapse drone status sidebar"
            >
              <ChevronRight className="w-5 h-5 stroke-[2.5]" />
            </button>
          </div>
        </div>

        <div className="w-full h-px bg-gradient-to-r from-transparent via-slate-300/80 to-transparent shrink-0"></div>

        <div className="flex flex-col flex-1 overflow-y-auto pb-24 styled-scrollbar gap-4 px-5 pt-4">
        {drones.map((drone) => (
          <div key={drone.id} className="flex flex-col p-5 shrink-0 bg-white/20 backdrop-blur-sm border border-slate-200/40 rounded-xl shadow-sm">
            <DroneCard drone={drone} override={overrides[drone.id]} />
          </div>
        ))}
        </div>
      </div>
    </>
  );
}

// Top-down quadcopter silhouette — replaces the airplane icon.
function DroneIcon({ className }: { className?: string }) {
  return (
    <svg
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.6"
      strokeLinecap="round"
      strokeLinejoin="round"
      className={className}
    >
      <circle cx="5" cy="5" r="2" />
      <circle cx="19" cy="5" r="2" />
      <circle cx="5" cy="19" r="2" />
      <circle cx="19" cy="19" r="2" />
      <path d="M6.5 6.5 L9 9" />
      <path d="M17.5 6.5 L15 9" />
      <path d="M6.5 17.5 L9 15" />
      <path d="M17.5 17.5 L15 15" />
      <rect x="9" y="9" width="6" height="6" rx="1" />
    </svg>
  );
}

function CircularProgress({
  percentage,
  colorClass,
  strokeColor,
}: {
  percentage: number;
  colorClass: string;
  strokeColor: string;
}) {
  const radius = 16;
  const circumference = 2 * Math.PI * radius;
  const strokeDashoffset = circumference - (percentage / 100) * circumference;

  return (
    <div className="relative w-12 h-12 flex items-center justify-center shrink-0">
      <svg className="absolute w-full h-full transform -rotate-90" viewBox="0 0 40 40">
        <circle
          cx="20" cy="20" r={radius}
          className="stroke-[#e2e8f0]"
          strokeWidth="3.5"
          fill="none"
        />
        <circle
          cx="20" cy="20" r={radius}
          stroke={strokeColor}
          strokeWidth="3.5"
          fill="none"
          strokeDasharray={circumference}
          strokeDashoffset={strokeDashoffset}
          strokeLinecap="round"
          className="transition-all duration-500 ease-in-out"
        />
      </svg>
      <div className="relative z-10 flex items-center justify-center">
        {percentage < 20 ? (
          <BatteryCharging className={`w-5 h-5 ${colorClass}`} />
        ) : (
          <DroneIcon className={`w-5 h-5 ${colorClass}`} />
        )}
      </div>
    </div>
  );
}

// Per-drone static condition image. All drones use the same shared
// condition image; drone_se still swaps to an override (drone_fail.png)
// when the failover script flags it DAMAGED.
const DRONE_CONDITION_IMAGES: Record<string, string> = {
  drone_nw: "/drones/drone.png",
  drone_ne: "/drones/drone.png",
  drone_sw: "/drones/drone.png",
  drone_se: "/drones/drone.png",
};

function DroneConditionImage({
  droneId,
  override,
}: {
  droneId: string;
  override?: DroneStatusOverride;
}) {
  const damaged = override?.damaged === true;
  const label = override?.label ?? "DAMAGED";
  const defaultSrc = DRONE_CONDITION_IMAGES[droneId];
  const overrideSrc = override?.image ? `/drones/${override.image}` : null;
  const src = damaged && overrideSrc ? overrideSrc : defaultSrc;
  if (!src) return null;
  return (
    <div className="relative w-full">
      {/* eslint-disable-next-line @next/next/no-img-element */}
      <img
        src={src}
        alt={`${droneId} condition`}
        className="w-full h-auto block"
      />
      {damaged && (
        <div className="absolute inset-0 flex items-center justify-center pointer-events-none">
          {/* Alarm backdrop — translucent red wash that also pulses so
           *  the badge remains legible against busy images. */}
          <div
            className="absolute inset-0 bg-red-600/30 mix-blend-multiply damaged-backdrop"
            aria-hidden
          />
          <div
            className="damaged-badge relative px-4 py-1.5 rounded-md bg-red-600 text-white font-black tracking-[0.35em] text-[22px] border-2 border-red-200 shadow-[0_0_18px_rgba(220,38,38,0.9)] uppercase"
            role="alert"
          >
            {label}
          </div>
        </div>
      )}
    </div>
  );
}

function DroneCard({
  drone,
  override,
}: {
  drone: Drone;
  override?: DroneStatusOverride;
}) {
  const damaged = override?.damaged === true;
  const isLowBattery = drone.battery < 20;
  const isMedBattery = drone.battery < 60 && drone.battery >= 20;

  // No red anywhere — critical uses purple to stay consistent with the
  // condition-image severity palette. A DAMAGED override forces the
  // purple treatment so the header matches the failure badge.
  const textColor = damaged
    ? "text-[#a855f7]"
    : isLowBattery
    ? "text-[#a855f7]"
    : isMedBattery
    ? "text-[#f59e0b]"
    : "text-[#10b981]";
  const strokeColor = damaged
    ? "#a855f7"
    : isLowBattery
    ? "#a855f7"
    : isMedBattery
    ? "#f59e0b"
    : "#10b981";

  return (
    <div className="flex flex-col h-full justify-center gap-4">
      <div className="flex items-center justify-between">

        <div className="flex items-center gap-3">
          <CircularProgress percentage={drone.battery} colorClass={textColor} strokeColor={strokeColor} />

          <div className="flex flex-col min-w-0">
            <h3 className="font-bold text-[#112a46] text-[15px]">Drone {(drone.id.includes('-') ? drone.id : drone.id).replace('-', ' ')}</h3>
            <p className="text-[10px] font-medium text-slate-800 [text-shadow:_0_1px_3px_rgb(255_255_255)] mt-0.5 whitespace-nowrap">
              Pos: {drone.x.toFixed(1)}, {drone.y.toFixed(1)} | Survivors: {drone.survivorsFound}
            </p>
          </div>
        </div>

        <div className={`font-bold text-[13px] ${textColor}`}>
          {drone.battery}%
        </div>
      </div>

      {/* Component-condition visualization (replaces the View Logs panel) */}
      <div className="bg-white/30 backdrop-blur-md rounded-md p-3 border border-slate-200/40">
        <DroneConditionImage droneId={drone.id} override={override} />
      </div>
    </div>
  );
}
