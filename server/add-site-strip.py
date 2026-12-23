#!/usr/bin/env python3
"""Adds the personal-site strip above Flight Review's bar. Cosmetic: if the
header changed upstream, the site is built without it rather than failing."""
import sys

style = """
		<link href="https://fonts.googleapis.com/css2?family=Geist:wght@500&display=swap" rel="stylesheet">
		<style>
			#header { position: sticky; }
			.container.content { margin-top: 35px; }
			#site-strip {
				display: flex; align-items: center; height: 32px;
				padding: 0 clamp(18px, 2.2vw, 32px);
				background: #f6f5f2; color: #2a2927;
				font: 500 14px/1 "Geist", ui-sans-serif, system-ui, sans-serif;
				letter-spacing: .02em; text-decoration: none;
			}
			#site-strip:hover { color: #a44ee0; }
		</style>
	</head>"""
strip = """<a id="site-strip" href="https://derick.mathews.one">Hi! I&rsquo;m Derick!</a>

	<nav id="header\""""


def add_strip(html):
    """Return the page with the strip added, or None if the header changed."""
    for old, new in (("\n\t</head>", style), ('<nav id="header"', strip)):
        if html.count(old) != 1:
            return None
        html = html.replace(old, new)
    return html


if __name__ == "__main__":
    path = sys.argv[1]
    result = add_strip(open(path).read())
    if result is None:
        print("WARNING: header.html changed upstream; built without the site strip")
    else:
        open(path, "w").write(result)
