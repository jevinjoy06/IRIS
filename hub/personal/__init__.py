"""Personal model (ME-05, docs/PERSONAL-MODEL.md): the typed user model that sits on top of ``facts``.

INV-1: nothing in this package may be imported by risk / gate / approval / budget / taint modules
(``tests/test_personal_import_guard.py`` enforces it). Importing this package does no I/O.
"""
