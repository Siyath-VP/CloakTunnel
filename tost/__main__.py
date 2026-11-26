import argparse
import sys


def main():
    parser = argparse.ArgumentParser(prog="tost", description="TCP over SSL Tunnel for Linux")
    parser.add_argument("--cli", metavar="PROFILE",
                        help="run a profile (name or path to a .tost file) without the GUI")
    args, gtk_args = parser.parse_known_args()
    if args.cli:
        from . import cli
        return cli.run(args.cli)
    from . import app
    return app.main([sys.argv[0], *gtk_args])


if __name__ == "__main__":
    sys.exit(main())
