#!/usr/bin/env python3
import argparse
import asyncio
import socket
from typing import List

from mavsdk import System


DRONE_NAME_TO_ID = {
    "drone_nw": 0,
    "drone_ne": 1,
    "drone_se": 2,
    "drone_sw": 3,
}


async def wait_connected(drone: System, name: str, timeout_s: float = 20.0) -> None:
    async def _wait() -> None:
        async for state in drone.core.connection_state():
            if state.is_connected:
                print(f"{name}: connected")
                return

    await asyncio.wait_for(_wait(), timeout=timeout_s)


async def arm_and_takeoff(drone_name: str, altitude_m: float) -> None:
    drone_id = DRONE_NAME_TO_ID[drone_name]
    port = 14540 + drone_id
    dashboard_server_port = 50051 + drone_id
    standalone_server_port = 50061 + drone_id
    name = drone_name

    def _port_open(p: int) -> bool:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.15)
            return s.connect_ex(("127.0.0.1", p)) == 0

    if _port_open(dashboard_server_port):
        print(f"{name}: attaching to dashboard mavsdk_server on :{dashboard_server_port}")
        drone = System(mavsdk_server_address="localhost", port=dashboard_server_port)
        await drone.connect()
    else:
        # Fallback: launch a standalone mavsdk_server backend.
        drone = System(port=standalone_server_port)
        print(f"{name}: connecting on udp://:{port}")
        await drone.connect(system_address=f"udp://:{port}")

    await wait_connected(drone, name)

    print(f"{name}: arming")
    await drone.action.arm()

    print(f"{name}: takeoff to {altitude_m:.1f}m")
    await drone.action.set_takeoff_altitude(altitude_m)
    await drone.action.takeoff()


async def run(drone_names: List[str], altitude_m: float) -> None:
    tasks = [arm_and_takeoff(drone_name, altitude_m) for drone_name in drone_names]
    results = await asyncio.gather(*tasks, return_exceptions=True)

    failures = []
    for drone_name, result in zip(drone_names, results):
        if isinstance(result, Exception):
            failures.append((drone_name, result))

    if failures:
        for drone_name, error in failures:
            print(f"{drone_name}: failed -> {error}")
        raise RuntimeError(f"{len(failures)} drone(s) failed arm/takeoff")

    print("All requested drones received arm+takeoff command.")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Arm and takeoff PX4 SITL drones to a target altitude.")
    parser.add_argument("--altitude", type=float, default=20.0, help="Takeoff altitude in meters (default: 20.0)")
    parser.add_argument(
        "--drones",
        type=str,
        nargs="+",
        choices=list(DRONE_NAME_TO_ID.keys()),
        default=list(DRONE_NAME_TO_ID.keys()),
        help="Drone names (default: drone_nw drone_ne drone_se drone_sw)",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    asyncio.run(run(args.drones, args.altitude))


if __name__ == "__main__":
    main()
