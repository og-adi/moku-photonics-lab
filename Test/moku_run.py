import os
import sys
from Test.moku_go_tester import MokuGoTester


def main() -> int:
    ip = os.getenv("MOKU_IP", "").strip()
    if not ip:
        print("Error: set MOKU_IP before running hardware tests (e.g. $env:MOKU_IP='<MOKU_IP>').")
        return 2
    tester = MokuGoTester(ip_address=ip, force_connect=True)

    tester.test_instrument_deploy_and_release()
    tester.test_wavegen_to_scope_loopback(frequency_hz=10_000.0, amplitude_vpp=2.0)
    tester.test_multi_instrument_mode()

    all_passed = True
    print(f"\nMoku:Go Test Report ({ip})\n" + "-" * 45)
    for r in tester.results:
        status = "PASS" if r.passed else "FAIL"
        print(f"[{status}] {r.name}: {r.details}")
        if not r.passed:
            all_passed = False

    return 0 if all_passed else 1


if __name__ == "__main__":
    sys.exit(main())