"use client";
import { useEffect, useRef } from "react";

interface Props {
  survivorId: string;
  videoSrc: string;
  onClose: () => void;
}

export default function ThermalVideoModal({ survivorId, videoSrc, onClose }: Props) {
  const cardRef = useRef<HTMLDivElement | null>(null);
  const videoRef = useRef<HTMLVideoElement | null>(null);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [onClose]);

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-label={`Thermal Imaging Scan Result for ${survivorId}`}
      onPointerDown={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
      style={{
        position: "fixed",
        inset: 0,
        background: "rgba(15, 23, 42, 0.55)",
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        zIndex: 200,
        padding: 16,
      }}
    >
      <div
        ref={cardRef}
        onPointerDown={(e) => e.stopPropagation()}
        style={{
          width: "min(880px, 100%)",
          background: "#0f172a",
          color: "#e2e8f0",
          border: "1px solid #334155",
          borderRadius: 10,
          boxShadow: "0 20px 50px rgba(0, 0, 0, 0.45)",
          fontFamily: "ui-sans-serif, sans-serif",
          overflow: "hidden",
          position: "relative",
        }}
      >
        <div
          style={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            padding: "10px 14px",
            background: "linear-gradient(90deg, #1e293b 0%, #0f172a 100%)",
            borderBottom: "1px solid #334155",
          }}
        >
          <div style={{ display: "flex", alignItems: "center", gap: 10 }}>
            <span
              aria-hidden
              style={{
                display: "inline-block",
                width: 10,
                height: 10,
                borderRadius: "50%",
                background: "#f97316",
                boxShadow: "0 0 0 3px rgba(249, 115, 22, 0.25)",
              }}
            />
            <div>
              <div
                style={{
                  fontSize: 10,
                  textTransform: "uppercase",
                  color: "#94a3b8",
                  letterSpacing: 0.6,
                }}
              >
                Thermal Imaging Scan Result
              </div>
              <div style={{ fontSize: 14, fontWeight: 700, color: "#f8fafc" }}>
                {survivorId}
              </div>
            </div>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="Close thermal video"
            style={{
              appearance: "none",
              background: "transparent",
              border: "1px solid #334155",
              color: "#cbd5e1",
              width: 28,
              height: 28,
              borderRadius: 6,
              cursor: "pointer",
              fontSize: 16,
              lineHeight: 1,
            }}
          >
            ×
          </button>
        </div>

        <div style={{ background: "#000" }}>
          <video
            ref={videoRef}
            src={videoSrc}
            autoPlay
            controls
            loop
            playsInline
            style={{ display: "block", width: "100%", maxHeight: "70vh" }}
          />
        </div>

        <div
          style={{
            padding: "8px 14px",
            fontSize: 11,
            color: "#94a3b8",
            borderTop: "1px solid #334155",
            background: "#0b1220",
          }}
        >
          Press <kbd style={{ color: "#e2e8f0" }}>Esc</kbd> or click outside to close.
        </div>
      </div>
    </div>
  );
}
