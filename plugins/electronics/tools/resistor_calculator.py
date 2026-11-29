"""Declarative metadata for the Phase 1 bidirectional 4-/5-band resistor calculator."""

TOOL_ID = "resistor_color_calculator"
TEMPLATE_PARTIAL = "partials/resistor_widget.html"
CLIENT_SCRIPT = "/static/js/resistor_tool.js"
SUPPORTED_BANDS = (4, 5)
SUPPORTED_E_SERIES = ("E12", "E24", "E48", "E96")
