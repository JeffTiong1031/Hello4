"""
MCP Server — exposes high_level_mcp and low_level_mcp endpoints consumed by
the GoDeye drone swarm dashboard (see dashboard_new/src/hooks/useReasoningGenerator.ts).

Run:
    pip install flask
    python server.py

All routes accept JSON and return {"status": "ok", "command": ..., "data": ...}.
"""

from flask import Flask, request, jsonify
from datetime import datetime, timezone

app = Flask(__name__)


# ---------------------------------------------------------------------------
# Shared response helper
# ---------------------------------------------------------------------------

def ok(command: str, data: dict):
    return jsonify({
        "status": "ok",
        "command": command,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "data": data,
    })


# ===========================================================================
# HIGH-LEVEL MCP ENDPOINTS
# Commands issued by the Commander node to coordinate the swarm at mission level.
# ===========================================================================

@app.route("/high_level_mcp/plan_active_phase", methods=["POST"])
def plan_active_phase():
    """
    Activate the current mission phase across the swarm.

    JSON body:
        phase  (str)  — "lawnmower" | "scan_building"
    """
    body = request.get_json(silent=True) or {}
    return ok("plan_active_phase", {"phase": body.get("phase")})


@app.route("/high_level_mcp/pre_flight_online_check", methods=["POST"])
def pre_flight_online_check():
    """
    Verify all drones are telemetry-live and ready to arm before takeoff.

    JSON body:
        drone_ids  (list[str])  — drone IDs expected to be online
    """
    body = request.get_json(silent=True) or {}
    return ok("pre_flight_online_check", {"drone_ids": body.get("drone_ids", [])})


@app.route("/high_level_mcp/assign_patrol_sector", methods=["POST"])
def assign_patrol_sector():
    """
    Lock a patrol-sector assignment for one or more drones.

    JSON body:
        drone_id   (str)              — drone to assign
        position   ({x, y})          — reference anchor position (metres)
        priority   (str)              — "high" | "standard" | "handoff"
    """
    body = request.get_json(silent=True) or {}
    return ok("assign_patrol_sector", {
        "drone_id": body.get("drone_id"),
        "position": body.get("position"),
        "priority": body.get("priority"),
    })


@app.route("/high_level_mcp/arm_fleet", methods=["POST"])
def arm_fleet():
    """
    Arm motors and establish offboard hold across all responding drones.

    JSON body:
        drone_ids  (list[str])  — optional; defaults to all active drones
    """
    body = request.get_json(silent=True) or {}
    return ok("arm_fleet", {"drone_ids": body.get("drone_ids", [])})


@app.route("/high_level_mcp/dispatch_scan_tracks", methods=["POST"])
def dispatch_scan_tracks():
    """
    Send drones from their launch hubs to their assigned scan-grid waypoints.

    JSON body:
        phase       (str)   — active mission phase
        drone_ids   (list)  — drones to dispatch
    """
    body = request.get_json(silent=True) or {}
    return ok("dispatch_scan_tracks", {
        "phase": body.get("phase"),
        "drone_ids": body.get("drone_ids", []),
    })


@app.route("/high_level_mcp/recall_for_charging", methods=["POST"])
def recall_for_charging():
    """
    Recall a low-battery drone to its hub and save its scan checkpoint.

    JSON body:
        drone_id    (str)        — drone to recall
        checkpoint  ({x, y})    — last known scan position
        battery_pct (float)     — current battery level
    """
    body = request.get_json(silent=True) or {}
    return ok("recall_for_charging", {
        "drone_id": body.get("drone_id"),
        "checkpoint": body.get("checkpoint"),
        "battery_pct": body.get("battery_pct"),
    })


@app.route("/high_level_mcp/land_at_base", methods=["POST"])
def land_at_base():
    """
    Command a drone to execute a landing sequence at its home hub.

    JSON body:
        drone_id  (str)  — drone to land
    """
    body = request.get_json(silent=True) or {}
    return ok("land_at_base", {"drone_id": body.get("drone_id")})


@app.route("/high_level_mcp/charge_start", methods=["POST"])
def charge_start():
    """
    Signal that ground-power charging has started for a docked drone.

    JSON body:
        drone_id    (str)    — drone docked and charging
        battery_pct (float)  — battery level at charge start
    """
    body = request.get_json(silent=True) or {}
    return ok("charge_start", {
        "drone_id": body.get("drone_id"),
        "battery_pct": body.get("battery_pct"),
    })


@app.route("/high_level_mcp/charge_end", methods=["POST"])
def charge_end():
    """
    Signal that charging is complete and the drone is ready for re-deployment.

    JSON body:
        drone_id    (str)    — drone whose charge cycle finished
        battery_pct (float)  — battery level at charge end
    """
    body = request.get_json(silent=True) or {}
    return ok("charge_end", {
        "drone_id": body.get("drone_id"),
        "battery_pct": body.get("battery_pct"),
    })


@app.route("/high_level_mcp/resume_from_checkpoint", methods=["POST"])
def resume_from_checkpoint():
    """
    Arm a freshly charged drone and navigate it back to its saved checkpoint.

    JSON body:
        drone_id    (str)      — drone to re-arm
        checkpoint  ({x, y})  — saved scan position to return to
    """
    body = request.get_json(silent=True) or {}
    return ok("resume_from_checkpoint", {
        "drone_id": body.get("drone_id"),
        "checkpoint": body.get("checkpoint"),
    })


@app.route("/high_level_mcp/resume_mission", methods=["POST"])
def resume_mission():
    """
    Resume a drone's designated scan route after it reacquires its checkpoint.

    JSON body:
        drone_id  (str)  — drone resuming its track
    """
    body = request.get_json(silent=True) or {}
    return ok("resume_mission", {"drone_id": body.get("drone_id")})


@app.route("/high_level_mcp/handle_drone_failure", methods=["POST"])
def handle_drone_failure():
    """
    Initiate the failover protocol for a drone that has gone offline.

    JSON body:
        drone_id  (str)  — failed drone ID
        reason    (str)  — failure cause, e.g. "thrust_loss"
    """
    body = request.get_json(silent=True) or {}
    return ok("handle_drone_failure", {
        "drone_id": body.get("drone_id"),
        "reason": body.get("reason", "thrust_loss"),
    })


@app.route("/high_level_mcp/query_nearest_drone", methods=["POST"])
def query_nearest_drone():
    """
    Query the agent mesh for the drone nearest to a failed unit — used to
    select the handoff recipient.

    JSON body:
        failed_drone_id  (str)  — ID of the drone that went offline
    """
    body = request.get_json(silent=True) or {}
    return ok("query_nearest_drone", {
        "failed_drone_id": body.get("failed_drone_id"),
    })


@app.route("/high_level_mcp/query_drone_mission_state", methods=["POST"])
def query_drone_mission_state():
    """
    Retrieve covered and remaining route segments for a drone from the
    Database Agent — a prerequisite for the handoff transfer.

    JSON body:
        drone_id  (str)  — drone whose mission state to fetch
    """
    body = request.get_json(silent=True) or {}
    return ok("query_drone_mission_state", {
        "drone_id": body.get("drone_id"),
    })


@app.route("/high_level_mcp/transfer_mission_state", methods=["POST"])
def transfer_mission_state():
    """
    Transfer remaining waypoints and sector assignment from a failed drone to
    its designated recipient.

    JSON body:
        from_drone_id  (str)  — source (failed) drone
        to_drone_id    (str)  — recipient drone
    """
    body = request.get_json(silent=True) or {}
    return ok("transfer_mission_state", {
        "from_drone_id": body.get("from_drone_id"),
        "to_drone_id": body.get("to_drone_id"),
    })


@app.route("/high_level_mcp/delegate_confirmation", methods=["POST"])
def delegate_confirmation():
    """
    Delegate a survivor detection event to the Database Agent for credibility
    gating and to the Best Route Agent for rescue-route calculation.

    JSON body:
        database_agent    (str)  — agent node ID handling DB confirmation
        best_route_agent  (str)  — agent node ID handling route planning
        survivor_id       (str)  — survivor event reference
        position          ({x, y})
    """
    body = request.get_json(silent=True) or {}
    return ok("delegate_confirmation", {
        "database_agent": body.get("database_agent"),
        "best_route_agent": body.get("best_route_agent"),
        "survivor_id": body.get("survivor_id"),
        "position": body.get("position"),
    })


@app.route("/high_level_mcp/delegate_flight_mission", methods=["POST"])
def delegate_flight_mission():
    """
    Retask a drone from its patrol grid to a focused mission mode (e.g.
    deep_scan_hover for bio-radar descent over a detected anomaly).

    JSON body:
        mode      (str)      — mission mode, e.g. "deep_scan_hover"
        drone_id  (str)      — drone to retask
        area      ({minX, minY, maxX, maxY})  — bounding area in metres
    """
    body = request.get_json(silent=True) or {}
    return ok("delegate_flight_mission", {
        "mode": body.get("mode"),
        "drone_id": body.get("drone_id"),
        "area": body.get("area"),
    })


@app.route("/high_level_mcp/survivor_event_review", methods=["POST"])
def survivor_event_review():
    """
    Open a review window after a drone reports a weak bio-radar signature —
    precedes the full sensor suite deployment.

    JSON body:
        survivor_id  (str)      — provisional survivor event ID
        position     ({x, y})  — detection coordinates
        drone_id     (str)      — detecting drone
        confidence   (int)      — raw detection confidence (0–100)
    """
    body = request.get_json(silent=True) or {}
    return ok("survivor_event_review", {
        "survivor_id": body.get("survivor_id"),
        "position": body.get("position"),
        "drone_id": body.get("drone_id"),
        "confidence": body.get("confidence"),
    })


@app.route("/high_level_mcp/assign_sensor_analysis", methods=["POST"])
def assign_sensor_analysis():
    """
    Deploy the full bio-radar sensor suite (cardiac waveform, acoustic, thermal)
    at a target position for confidence-gate validation.

    JSON body:
        position   ({x, y})  — sensor deployment coordinates
        drone_id   (str)     — drone running the sensor suite
    """
    body = request.get_json(silent=True) or {}
    return ok("assign_sensor_analysis", {
        "position": body.get("position"),
        "drone_id": body.get("drone_id"),
    })


@app.route("/high_level_mcp/survivor_event_confirm", methods=["POST"])
def survivor_event_confirm():
    """
    Confirm a survivor detection event after the Database Agent credibility
    gate passes (confidence ≥ 60%).

    JSON body:
        survivor_id   (str)    — confirmed survivor ID
        position      ({x, y})
        confidence    (int)
        timestamp     (str)    — ISO-8601
    """
    body = request.get_json(silent=True) or {}
    return ok("survivor_event_confirm", {
        "survivor_id": body.get("survivor_id"),
        "position": body.get("position"),
        "confidence": body.get("confidence"),
        "timestamp": body.get("timestamp"),
    })


@app.route("/high_level_mcp/request_route_optimization", methods=["POST"])
def request_route_optimization():
    """
    Ask the Best Route Agent to compute a safe rescue corridor from the
    nearest charging hub to the confirmed survivor position, honouring
    collapse-zone and debris exclusions.

    JSON body:
        agent   (str)       — "best_route_agent"
        origin  ({x, y})   — route start (nearest hub)
        target  ({x, y})   — survivor position
        constraints  (obj) — avoidCollapsedStructures, avoidDebris, etc.
    """
    body = request.get_json(silent=True) or {}
    return ok("request_route_optimization", {
        "agent": body.get("agent"),
        "origin": body.get("origin"),
        "target": body.get("target"),
        "constraints": body.get("constraints", {}),
    })


@app.route("/high_level_mcp/survivor_alert_broadcast", methods=["POST"])
def survivor_alert_broadcast():
    """
    Broadcast a confirmed survivor alert to all subscribed nodes and the
    ground-control dashboard.

    JSON body:
        survivor_id   (str)
        position      ({x, y})
        confidence    (int)
        route_hint    (str)   — recommended rescue hub and approach
        timestamp     (str)   — ISO-8601
    """
    body = request.get_json(silent=True) or {}
    return ok("survivor_alert_broadcast", {
        "survivor_id": body.get("survivor_id"),
        "position": body.get("position"),
        "confidence": body.get("confidence"),
        "route_hint": body.get("route_hint"),
        "timestamp": body.get("timestamp"),
    })


@app.route("/high_level_mcp/back_to_base", methods=["POST"])
def back_to_base():
    """
    Order all drones to return to their home hubs after completing scan tracks.

    JSON body:
        drone_ids  (list[str])  — optional; defaults to all active drones
    """
    body = request.get_json(silent=True) or {}
    return ok("back_to_base", {"drone_ids": body.get("drone_ids", [])})


@app.route("/high_level_mcp/landing_complete", methods=["POST"])
def landing_complete():
    """
    Acknowledge that all drones have touched down at their home hubs and
    begin mission wind-down.

    JSON body:
        drone_ids  (list[str])  — drones that have landed
    """
    body = request.get_json(silent=True) or {}
    return ok("landing_complete", {"drone_ids": body.get("drone_ids", [])})


@app.route("/high_level_mcp/get_mission_summary", methods=["POST"])
def get_mission_summary():
    """
    Retrieve the post-mission debrief packet for a specific drone: flight
    vectors, sensor event timeline, survivor contacts, and battery cycles.

    JSON body:
        drone_id  (str)  — drone whose debrief to retrieve
    """
    body = request.get_json(silent=True) or {}
    return ok("get_mission_summary", {"drone_id": body.get("drone_id")})


@app.route("/high_level_mcp/mission_end", methods=["POST"])
def mission_end():
    """
    Close the mission reasoning stream and stand down the commander node.

    JSON body:
        reason  (str)  — "atexit_signal" | "objectives_satisfied"
    """
    body = request.get_json(silent=True) or {}
    return ok("mission_end", {"reason": body.get("reason")})


# ===========================================================================
# LOW-LEVEL MCP ENDPOINTS
# Commands executed by individual agent nodes (drones, detection, database,
# best_route). The <agent_id> path segment identifies the target node, e.g.
# "drone_nw", "drone_ne", "detection", "database", "best_route".
# ===========================================================================

@app.route("/low_level_mcp/<agent_id>/ready", methods=["POST"])
def agent_ready(agent_id):
    """
    Agent node startup handshake — signals that this node is online and
    waiting for commander instructions.

    JSON body:
        battery_pct  (float)    — battery level at startup
        position     ({x, y})  — spawn position in metres
    """
    body = request.get_json(silent=True) or {}
    return ok(f"{agent_id}.ready", {"agent_id": agent_id, **body})


@app.route("/low_level_mcp/<agent_id>/apply_phase", methods=["POST"])
def apply_phase(agent_id):
    """
    Apply a new mission phase to this agent's track and sweep parameters.

    JSON body:
        phase  (str)  — "lawnmower" | "scan_building"
    """
    body = request.get_json(silent=True) or {}
    return ok(f"{agent_id}.apply_phase", {"agent_id": agent_id, "phase": body.get("phase")})


@app.route("/low_level_mcp/<agent_id>/report_online", methods=["POST"])
def report_online(agent_id):
    """
    Report successful pre-flight online check for this drone.

    JSON body:
        battery_pct  (float)
        position     ({x, y})
    """
    body = request.get_json(silent=True) or {}
    return ok(f"{agent_id}.report_online", {"agent_id": agent_id, **body})


@app.route("/low_level_mcp/<agent_id>/set_patrol_sector", methods=["POST"])
def set_patrol_sector(agent_id):
    """
    Lock this drone's patrol sector and begin the configured sweep pattern.

    JSON body:
        sector    (str)      — "NW" | "NE" | "SE" | "SW"
        position  ({x, y})  — anchor reference point
        priority  (str)      — "high" | "standard"
    """
    body = request.get_json(silent=True) or {}
    return ok(f"{agent_id}.set_patrol_sector", {"agent_id": agent_id, **body})


@app.route("/low_level_mcp/<agent_id>/arm_and_takeoff", methods=["POST"])
def arm_and_takeoff(agent_id):
    """
    Arm this drone's motors and execute the takeoff sequence into offboard hold.

    JSON body:
        target_altitude  (float)  — takeoff altitude in metres
    """
    body = request.get_json(silent=True) or {}
    return ok(f"{agent_id}.arm_and_takeoff", {"agent_id": agent_id, **body})


@app.route("/low_level_mcp/<agent_id>/offboard_set_position", methods=["POST"])
def offboard_set_position(agent_id):
    """
    Publish an offboard position setpoint — used to move the drone to the
    first assigned waypoint after takeoff.

    JSON body:
        position  ({x, y, z})  — target position in metres (NED frame)
    """
    body = request.get_json(silent=True) or {}
    return ok(f"{agent_id}.offboard_set_position", {"agent_id": agent_id, **body})


@app.route("/low_level_mcp/<agent_id>/rtl_for_recharge", methods=["POST"])
def rtl_for_recharge(agent_id):
    """
    Trigger Return-to-Launch on this drone due to low battery, saving the
    current scan position as a checkpoint before departure.

    JSON body:
        checkpoint   ({x, y})  — position to resume from after recharge
        battery_pct  (float)   — battery level that triggered the recall
    """
    body = request.get_json(silent=True) or {}
    return ok(f"{agent_id}.rtl_for_recharge", {"agent_id": agent_id, **body})


@app.route("/low_level_mcp/<agent_id>/land", methods=["POST"])
def land(agent_id):
    """
    Execute a precision landing at the drone's home hub and engage the
    ground-power interface.

    JSON body:
        hub_position  ({x, y})  — hub landing pad coordinates
    """
    body = request.get_json(silent=True) or {}
    return ok(f"{agent_id}.land", {"agent_id": agent_id, **body})


@app.route("/low_level_mcp/<agent_id>/charge_start", methods=["POST"])
def low_charge_start(agent_id):
    """
    Notify this agent that ground-power charging has been connected.

    JSON body:
        battery_pct  (float)  — battery level at charge start
    """
    body = request.get_json(silent=True) or {}
    return ok(f"{agent_id}.charge_start", {"agent_id": agent_id, **body})


@app.route("/low_level_mcp/<agent_id>/charge_end", methods=["POST"])
def low_charge_end(agent_id):
    """
    Notify this agent that charging is complete and the drone is ready to fly.

    JSON body:
        battery_pct  (float)  — battery level at charge end
    """
    body = request.get_json(silent=True) or {}
    return ok(f"{agent_id}.charge_end", {"agent_id": agent_id, **body})


@app.route("/low_level_mcp/<agent_id>/goto_checkpoint", methods=["POST"])
def goto_checkpoint(agent_id):
    """
    Navigate this drone to a previously saved scan checkpoint after recharging.

    JSON body:
        checkpoint  ({x, y})  — target position in metres
    """
    body = request.get_json(silent=True) or {}
    return ok(f"{agent_id}.goto_checkpoint", {"agent_id": agent_id, **body})


@app.route("/low_level_mcp/<agent_id>/resume_path", methods=["POST"])
def resume_path(agent_id):
    """
    Resume the drone's designated scan route from its reacquired checkpoint.

    JSON body:
        checkpoint  ({x, y})  — reacquired checkpoint position
    """
    body = request.get_json(silent=True) or {}
    return ok(f"{agent_id}.resume_path", {"agent_id": agent_id, **body})


@app.route("/low_level_mcp/<agent_id>/emit_thrust_loss", methods=["POST"])
def emit_thrust_loss(agent_id):
    """
    Broadcast a CRITICAL thrust-loss event from this drone, initiating the
    failover handoff protocol.

    JSON body:
        position  ({x, y})  — position at time of failure
        reason    (str)      — failure description
    """
    body = request.get_json(silent=True) or {}
    return ok(f"{agent_id}.emit_thrust_loss", {"agent_id": agent_id, **body})


@app.route("/low_level_mcp/<agent_id>/report_nearest_peer", methods=["POST"])
def report_nearest_peer(agent_id):
    """
    Report the nearest available peer drone to the commander for handoff
    assignment selection.

    JSON body:
        nearest_drone_id  (str)      — ID of the nearest peer drone
        distance_m        (float)    — Euclidean distance in metres
    """
    body = request.get_json(silent=True) or {}
    return ok(f"{agent_id}.report_nearest_peer", {"agent_id": agent_id, **body})


@app.route("/low_level_mcp/<agent_id>/standby_for_handoff", methods=["POST"])
def standby_for_handoff(agent_id):
    """
    Place this drone in standby mode ready to receive a mission-state handoff
    from a failed peer.

    JSON body:
        from_drone_id  (str)      — drone whose route will be transferred
        position       ({x, y})  — this drone's current position
        battery_pct    (float)
    """
    body = request.get_json(silent=True) or {}
    return ok(f"{agent_id}.standby_for_handoff", {"agent_id": agent_id, **body})


@app.route("/low_level_mcp/<agent_id>/transfer_mission_state", methods=["POST"])
def transfer_mission_state_low(agent_id):
    """
    Initiate outbound transfer of this drone's mission state (covered buildings,
    remaining waypoints) to the designated recipient.

    JSON body:
        to_drone_id   (str)       — recipient drone
        covered       (list[str]) — buildings already scanned
        remaining     (list[str]) — buildings still in route
        last_position ({x, y})
    """
    body = request.get_json(silent=True) or {}
    return ok(f"{agent_id}.transfer_mission_state", {"agent_id": agent_id, **body})


@app.route("/low_level_mcp/<agent_id>/receive_mission_state", methods=["POST"])
def receive_mission_state(agent_id):
    """
    Buffer and ingest the incoming mission-state packet from a failed peer
    (covered buildings index + remaining waypoints).

    JSON body:
        from_drone_id  (str)
        covered        (list[str])
        remaining      (list[str])
        last_position  ({x, y})
    """
    body = request.get_json(silent=True) or {}
    return ok(f"{agent_id}.receive_mission_state", {"agent_id": agent_id, **body})


@app.route("/low_level_mcp/<agent_id>/confirm_transfer_complete", methods=["POST"])
def confirm_transfer_complete(agent_id):
    """
    Confirm that mission-state data has been fully transmitted to the
    recipient drone and close the transfer window.

    JSON body:
        to_drone_id  (str)
    """
    body = request.get_json(silent=True) or {}
    return ok(f"{agent_id}.confirm_transfer_complete", {"agent_id": agent_id, **body})


@app.route("/low_level_mcp/<agent_id>/assume_sector", methods=["POST"])
def assume_sector(agent_id):
    """
    Accept a new sector assignment inherited from a failed drone and resume
    the remaining route from the last covered waypoint.

    JSON body:
        sector          (str)       — sector quadrant, e.g. "SE"
        remaining       (list[str]) — waypoints to complete
        origin_drone_id (str)       — failed drone whose sector this was
    """
    body = request.get_json(silent=True) or {}
    return ok(f"{agent_id}.assume_sector", {"agent_id": agent_id, **body})


@app.route("/low_level_mcp/<agent_id>/move_to_thermal_target", methods=["POST"])
def move_to_thermal_target(agent_id):
    """
    Route this drone to a thermal anomaly detected during lawnmower scan,
    locking the thermal imager on the heat signature.

    JSON body:
        position     ({x, y})  — anomaly coordinates
        altitude_m   (float)   — scan altitude to maintain
    """
    body = request.get_json(silent=True) or {}
    return ok(f"{agent_id}.move_to_thermal_target", {"agent_id": agent_id, **body})


@app.route("/low_level_mcp/<agent_id>/switch_mission_mode", methods=["POST"])
def switch_mission_mode(agent_id):
    """
    Switch this drone's active mission mode (e.g. from patrol to
    BIO_RADAR_SCAN for a deep-hover descent over a detection zone).

    JSON body:
        mode      (str)      — target mode, e.g. "BIO_RADAR_SCAN"
        position  ({x, y})  — activation coordinates
    """
    body = request.get_json(silent=True) or {}
    return ok(f"{agent_id}.switch_mission_mode", {"agent_id": agent_id, **body})


@app.route("/low_level_mcp/<agent_id>/inspect_descend", methods=["POST"])
def inspect_descend(agent_id):
    """
    Descend to close-range sensor altitude directly above a detected anomaly
    for a high-resolution sensor pass.

    JSON body:
        position      ({x, y})  — target coordinates
        altitude_m    (float)   — descent target altitude
    """
    body = request.get_json(silent=True) or {}
    return ok(f"{agent_id}.inspect_descend", {"agent_id": agent_id, **body})


@app.route("/low_level_mcp/<agent_id>/run_sensor_suite", methods=["POST"])
def run_sensor_suite(agent_id):
    """
    Activate the full bio-radar sensor suite (cardiac waveform, acoustic
    channel, thermal overlay) and forward the consolidated packet to the
    Database Agent for confidence-gate validation.

    JSON body:
        position    ({x, y})  — sensor deployment position
        confidence  (int)     — initial detection confidence (0–100)
    """
    body = request.get_json(silent=True) or {}
    return ok(f"{agent_id}.run_sensor_suite", {"agent_id": agent_id, **body})


@app.route("/low_level_mcp/<agent_id>/return_to_base", methods=["POST"])
def return_to_base(agent_id):
    """
    Navigate this drone back to its home hub after completing its scan segment.

    JSON body:
        hub_position  ({x, y})  — home hub coordinates
    """
    body = request.get_json(silent=True) or {}
    return ok(f"{agent_id}.return_to_base", {"agent_id": agent_id, **body})


@app.route("/low_level_mcp/<agent_id>/stand_down", methods=["POST"])
def stand_down(agent_id):
    """
    Stand this drone down after landing — disarms motors and closes the agent
    node's active task queue.

    JSON body:  (empty or optional metadata)
    """
    body = request.get_json(silent=True) or {}
    return ok(f"{agent_id}.stand_down", {"agent_id": agent_id, **body})


@app.route("/low_level_mcp/<agent_id>/transmit_mission_log", methods=["POST"])
def transmit_mission_log(agent_id):
    """
    Compile and transmit this drone's mission debrief packet — flight path
    vectors, sensor event timeline, survivor contacts, and battery cycle data.

    JSON body:
        survivors_found  (int)
        battery_pct      (float)   — final battery level
        position         ({x, y})  — final position
    """
    body = request.get_json(silent=True) or {}
    return ok(f"{agent_id}.transmit_mission_log", {"agent_id": agent_id, **body})


# ---------------------------------------------------------------------------
# Detection Agent low-level commands
# ---------------------------------------------------------------------------

@app.route("/low_level_mcp/detection/emit_survivor_found", methods=["POST"])
def detection_emit_survivor_found():
    """
    Publish a survivor-found event from the Detection Agent after thermal or
    bio-radar signature confirmation.

    JSON body:
        position    ({x, y})  — detection coordinates
        confidence  (int)     — signal confidence (0–100)
        sensor_type (str)     — "thermal" | "bio_radar"
        timestamp   (str)     — ISO-8601
    """
    body = request.get_json(silent=True) or {}
    return ok("detection.emit_survivor_found", body)


@app.route("/low_level_mcp/detection/request_confirmation", methods=["POST"])
def detection_request_confirmation():
    """
    Request from the Detection Agent that the Database Agent and Best Route
    Agent validate the detected signature and compute a rescue route.

    JSON body:
        survivor_id       (str)
        position          ({x, y})
        confidence        (int)
        requesting_drone  (str)  — drone that triggered the detection
    """
    body = request.get_json(silent=True) or {}
    return ok("detection.request_confirmation", body)


@app.route("/low_level_mcp/detection/detect_heartbeat", methods=["POST"])
def detection_detect_heartbeat():
    """
    Report a weak heartbeat signature near a building — preliminary signal
    before the full bio-radar sensor suite is deployed.

    JSON body:
        position    ({x, y})
        confidence  (int)
    """
    body = request.get_json(silent=True) or {}
    return ok("detection.detect_heartbeat", body)


# ---------------------------------------------------------------------------
# Database Agent low-level commands
# ---------------------------------------------------------------------------

@app.route("/low_level_mcp/database/record_survivor_event", methods=["POST"])
def database_record_survivor_event():
    """
    Persist a survivor detection event after it passes the credibility gate
    (confidence ≥ 60%).

    JSON body:
        survivor_id  (str)
        position     ({x, y})
        confidence   (int)
        timestamp    (str)   — ISO-8601
        drone_id     (str)   — attributing drone
    """
    body = request.get_json(silent=True) or {}
    return ok("database.record_survivor_event", body)


@app.route("/low_level_mcp/database/fetch_drone_mission_state", methods=["POST"])
def database_fetch_drone_mission_state():
    """
    Fetch the current mission state for a given drone from the database —
    returns covered buildings and remaining route segments.

    JSON body:
        drone_id  (str)  — drone whose state to retrieve
    """
    body = request.get_json(silent=True) or {}
    return ok("database.fetch_drone_mission_state", {
        "drone_id": body.get("drone_id"),
        "covered": [],
        "remaining": [],
    })


# ---------------------------------------------------------------------------
# Best Route Agent low-level commands
# ---------------------------------------------------------------------------

@app.route("/low_level_mcp/best_route/recommend_nearest", methods=["POST"])
def best_route_recommend_nearest():
    """
    Recommend the nearest charging hub and approach path to a survivor
    position, using the static map's charging-centre and road network data.

    JSON body:
        survivor_position  ({x, y})
        hub_name           (str)      — nearest charging centre name
        hub_position       ({x, y})
        distance_m         (float)
        road_hint          (str)      — recommended approach road
    """
    body = request.get_json(silent=True) or {}
    return ok("best_route.recommend_nearest", body)


@app.route("/low_level_mcp/best_route/compute_safe_route", methods=["POST"])
def best_route_compute_safe_route():
    """
    Run the safe-path solver to compute a rescue corridor from a hub to a
    confirmed survivor, honouring collapse-zone and debris exclusions.

    JSON body:
        origin       ({x, y})  — route start position (hub)
        target       ({x, y})  — survivor position
        constraints  (obj)     — avoidCollapsedStructures, avoidDebris, etc.
    """
    body = request.get_json(silent=True) or {}
    return ok("best_route.compute_safe_route", body)


# ===========================================================================
# Entry point
# ===========================================================================

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5100, debug=True)
