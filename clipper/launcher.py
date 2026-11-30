"""Ponto de entrada do executável (PyInstaller) e do modo desenvolvimento: python launcher.py"""
import sys

from gtaclipper.__main__ import main

if __name__ == "__main__":
    sys.exit(main())
