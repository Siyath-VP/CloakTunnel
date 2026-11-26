import argparse
import sys


def main():
    parser = argparse.ArgumentParser(prog="tcp-over-ssl-tunnel", description="TCP over SSL Tunnel for Linux")
    parser.add_argument("--cli", metavar="PROFILE",
                        help="run a profile (name or path to a .tost file) without the GUI")
    parser.add_argument("--restore-network", action="store_true",
                        help="remove traffic-routing rules left behind by a crash")
    args, gtk_args = parser.parse_known_args()
    if args.restore_network:
        from . import routeall
        ok = routeall.restore_network()
        print("Network routing restored." if ok else "Could not restore (permission denied?).")
        return 0 if ok else 1
    if args.cli:
        from . import cli
        return cli.run(args.cli)
    from . import app
    return app.main([sys.argv[0], *gtk_args])


if __name__ == "__main__":
    sys.exit(main())
