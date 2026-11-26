import argparse
import os
import sys


def main():
    if os.name == "nt" and sys.argv[1:2] == ["--route-helper"]:
        from .winroute import helper_main  # started elevated by VPN mode
        return helper_main(sys.argv[2:])
    from .profile import migrate_legacy_config
    migrate_legacy_config()  # settings from the old "TCP over SSL Tunnel" name
    parser = argparse.ArgumentParser(prog="cloaktunnel", description="CloakTunnel")
    parser.add_argument("--cli", metavar="PROFILE",
                        help="run a profile (name or path to a .tost file) without the GUI")
    # Frozen (PyInstaller) builds ship only the Qt UI.
    default_ui = "qt" if os.name == "nt" or getattr(sys, "frozen", False) else "gtk"
    parser.add_argument("--ui", choices=("gtk", "qt"), default=default_ui,
                        help="user interface toolkit (default: qt on Windows, gtk elsewhere)")
    if os.name != "nt":
        parser.add_argument("--restore-network", action="store_true",
                            help="remove traffic-routing rules left behind by a crash")
    args, rest = parser.parse_known_args()
    if getattr(args, "restore_network", False):
        from . import routeall
        ok = routeall.restore_network()
        print("Network routing restored." if ok else "Could not restore (permission denied?).")
        return 0 if ok else 1
    if args.cli:
        from . import cli
        return cli.run(args.cli)
    if args.ui == "qt":
        from . import qtapp
        return qtapp.main([sys.argv[0], *rest])
    from . import app
    return app.main([sys.argv[0], *rest])


if __name__ == "__main__":
    sys.exit(main())
