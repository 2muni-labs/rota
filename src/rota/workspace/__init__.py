"""Workspace server and its static client (technical design 4.15, ADR 0055).

Standard library only. The pipeline never imports this package; the server
reads pipeline data through the rota output contract (technical design 4.13).
"""
