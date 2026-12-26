"""Сборка локального профиля по явной команде пользователя."""
import argparse
import os
import subprocess
from pathlib import Path

from .sandbox import STACK_PROFILES


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stack", choices=sorted(STACK_PROFILES.keys() - {"generic"}))
    stack = parser.parse_args().stack
    images = Path(__file__).with_name("sandbox_images")
    subprocess.run(
        [os.getenv("PROVERYALKA_DOCKER_BIN", "docker"), "build", "-t", STACK_PROFILES[stack].default_image,
         "-f", f"Dockerfile.{stack}", "."],
        cwd=images, check=True,
    )


if __name__ == "__main__":
    main()
