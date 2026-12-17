"""The one-page report of an analyzed RNA sample (``docs/sample-report.md``).

``build.render_svg`` draws one SVG from a stored ``AnalysisResult`` and, when it is
the bundle the result was made with, the loaded reference bundle. The page embeds
that SVG; ``convert`` turns the same bytes into PDF and PNG. Nothing here decides
anything: no score, call or rank is computed or changed.
"""
