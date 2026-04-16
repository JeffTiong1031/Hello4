## Plan: Live 2D Drone Dashboard Sync

Build a local web dashboard using Next.js frontend + FastAPI telemetry bridge to render a 2D world map that stays synced with Gazebo/PX4 drone movement in near real time. Use MAVSDK as primary data source and Gazebo pose as fallback, dynamic drone auto-discovery, 20 Hz streaming, display-only controls for v1, and telemetry logging for replay.

**Steps**
1. Phase 1 - Architecture and interfaces (foundation)
1. Define a shared telemetry contract for frontend/backend payloads (drone id/name, x/y/z in world meters, heading, speed, timestamp, source, health) and include optional trail points and replay metadata.
2. Reuse coordinate conversion logic from [scripts/generate_top_view_map.py](scripts/generate_top_view_map.py) so world coordinates map consistently to screen space. This blocks rendering and replay alignment.
3. Define source-priority policy: MAVSDK primary stream, Gazebo pose fallback when MAVSDK stream drops/stales beyond threshold. This blocks sync reliability behavior.

1. Phase 2 - Backend telemetry bridge (depends on Phase 1)
1. Add a FastAPI service entrypoint under [scripts](scripts) (for example, scripts/dashboard_backend.py) that manages WebSocket broadcast and replay-log writing.
2. Implement dynamic fleet discovery by scanning expected MAVSDK ports and/or active model names from launcher conventions in [scripts/launch_4_drones_gpu.sh](scripts/launch_4_drones_gpu.sh), then maintaining a live registry of connected drones.
3. For each active drone, subscribe/poll MAVSDK telemetry at 20 Hz, normalize into world-frame positions, compute heading/speed, and publish merged fleet updates on one WebSocket channel.
4. Implement Gazebo fallback provider (read simulator pose state) only when primary telemetry is stale; annotate payload source field for UI diagnostics.
5. Persist telemetry stream to timestamped log files (JSONL preferred) in a logs subfolder for replay mode.
6. Expose health endpoints (service up, connected drones count, per-source status) for troubleshooting.

1. Phase 3 - Next.js dashboard app (parallel with parts of Phase 2 after payload contract is fixed)
1. Create a Next.js app in a new dashboard folder (for example, dashboard/) with a single-page live map view and status panel.
2. Build a 2D map layer from world artifacts:
- Load static scene entities from [world/target_buildings.json](world/target_buildings.json).
- Reuse/generated top-view styling aligned with [scripts/generate_top_view_map.py](scripts/generate_top_view_map.py).
- Use fixed top-down camera by default, with optional pan/zoom toggle.
3. Implement live WebSocket client with reconnect/backoff and local interpolation so motion remains smooth between 20 Hz updates.
4. Render drone markers with per-layer toggles: id/name, heading arrow, altitude, speed, trail history.
5. Add source/latency indicators to show MAVSDK vs Gazebo fallback and end-to-end timing.
6. Add replay mode reading saved telemetry logs, with play/pause/seek and same marker/toggle pipeline as live mode.

1. Phase 4 - Unified local run workflow (depends on Phases 2 and 3)
1. Add one start command/script that launches backend + frontend together for local development.
2. Ensure existing sim launch flow in [scripts/launch_4_drones_gpu.sh](scripts/launch_4_drones_gpu.sh) remains unchanged and compatible.
3. Document startup order, ports, and troubleshooting in [README.md](README.md).

1. Phase 5 - Validation and hardening (depends on all prior phases)
1. Verify spatial consistency by comparing drone paths against known map landmarks from [world/disaster_zone_newest.sdf](world/disaster_zone_newest.sdf) and [world/target_buildings.json](world/target_buildings.json).
2. Measure latency budget from telemetry timestamp to rendered frame; tune for under 80 ms on local machine (batching, render throttling, interpolation window).
3. Test resilience cases: one drone disconnect, MAVSDK stall, fallback activation, backend restart, frontend reconnect.
4. Validate replay fidelity by recording a short mission and confirming replayed path/heading/speed match live run.

**Relevant files**
- [/home/user/godeye-drone/scripts/arm_takeoff_20m.py](scripts/arm_takeoff_20m.py) - MAVSDK multi-drone connection pattern to reuse for telemetry sessions.
- [/home/user/godeye-drone/scripts/generate_top_view_map.py](scripts/generate_top_view_map.py) - world-to-screen mapping logic and map bounds behavior.
- [/home/user/godeye-drone/scripts/launch_4_drones_gpu.sh](scripts/launch_4_drones_gpu.sh) - drone naming/spawn conventions to inform auto-discovery defaults.
- [/home/user/godeye-drone/world/target_buildings.json](world/target_buildings.json) - static map entities and world-space anchors for the 2D layer.
- [/home/user/godeye-drone/world/disaster_zone_newest.sdf](world/disaster_zone_newest.sdf) - world frame definition and coordinate context.
- [/home/user/godeye-drone/README.md](README.md) - run instructions and developer workflow updates.

**Verification**
1. Start sim + backend + dashboard and confirm all discovered drones appear and move in 2D when drones move in Gazebo.
2. Confirm 20 Hz inbound updates and visually smooth motion at UI render rate with interpolation enabled.
3. Force MAVSDK interruption and confirm Gazebo fallback activates automatically and UI source indicator changes.
4. Enable/disable each marker layer toggle (id, heading, altitude, speed, trail) and confirm independent behavior.
5. Record a mission log, run replay, and compare path overlays between live and replay for consistency.
6. Capture local latency samples and confirm median and p95 stay within target where feasible.

**Decisions**
- Included scope:
- Next.js frontend + Python FastAPI backend.
- MAVSDK primary telemetry with Gazebo fallback.
- Dynamic fleet auto-detection.
- 20 Hz update pipeline.
- Fixed top-down default with optional pan/zoom.
- Display-only v1 (no arm/takeoff/land controls yet).
- Local-only deployment.
- Telemetry logging + replay support.
- Excluded for v1:
- Cloud/internet deployment and auth.
- Flight control actions from dashboard.
- Full GIS/tile-map integration.

**Further Considerations**
1. 80 ms target is ambitious but achievable locally; if p95 exceeds target, prioritize interpolation and reduced payload size before lowering visual detail.
2. For replay storage, JSONL is simplest for debugging; binary formats can be added later if file size becomes a concern.
3. If you later need strict map-scale precision against real geodesy, add explicit ENU conversion utilities tied to world spherical coordinates.