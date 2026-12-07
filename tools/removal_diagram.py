"""Draws the removal workflow: every step, decision and gate between an ArcGIS Online item and its removal.

Why: the maintainer discusses the process with the team from the site (asked for 7 December 2026). The rules it
draws are docs/removal-criteria.md; change both together.

Writes (no data, nobody named):
  docs/removal-workflow.svg            fixed colours, for documents and slides
  dashboard/full_template.html         the same drawing between the REMOVAL-DIAGRAM markers, in the page's own
                                       colours (light and dark)

    python tools/removal_diagram.py
"""
import os
import re
import textwrap

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# kind: step (automatic), lookup (needs the maintainer's hand), gate (automatic check), human (maintainer decides),
# candidate, done. side: what happens when a gate says no.
FLOW = [
    ("step", "1. Daily snapshot", "ArcGIS Online's member and item reports, read every day at 06:30.", None),
    ("lookup", "2. Who is this person?", "Entra lookup (the maintainer's sign-in: Mondays, and every working day to 31 Dec 2026) "
     "and the TAMU directory (every run): status, department, major, supervisor.", None),
    ("gate", "Gate 1: left Texas A&M?", "Not in Entra, or in Entra with no current-affiliation group.",
     ("keep", "Current: status 0", "Nothing happens.")),
    ("gate", "Gate 2: not protected?", "Not an administrator, the operator, on the protected list or overridden. An ArcGIS "
     "login counts as its owner's.", ("keep", "Protected", "Never removed.")),
    ("step", "3. Notice: status 1", "The owner and their most recent supervisor on record are emailed. 30 days to collect "
     "what they need.", None),
    ("gate", "Gate 3: still gone after 30 days?", "A fresh Entra lookup still shows no affiliation.",
     ("keep", "Came back", "Back to status 0.")),
    ("step", "4. Flagged: status 2", "Accounts with no items and no groups have nothing to back up: they go to gate 7.", None),
    ("human", "Gate 4: year restored to the Lifeboat?", "Only years the maintainer has confirmed restored (now 2010 to 2013).",
     ("wait", "Waits", "Until the maintainer confirms that year.")),
    ("gate", "Gate 5: complete backup in the Lifeboat?", "Same item, layers, fields and feature counts; its owner; its "
     "sharing, groups and their owners; what it uses (never pointing back at ArcGIS Online) and what uses it; usable; unchanged since the copy.",
     ("keep", "Backup failed", "Kept until a new check passes.")),
    ("gate", "Gate 6: nobody current uses it?", "Not shared with the organization or the public, no group with a current "
     "member, nothing kept depends on it.", ("keep", "In use", "Kept.")),
    ("candidate", "Candidate for removal", "Listed on the Backup check page with everything the decision weighs.", None),
    ("human", "Gate 7: the maintainer approves this set in writing", "Reviewed item by item; the approval covers that one set. "
     "Before the first set: one item of each kind deleted, restored to ArcGIS Online and checked.", ("keep", "Not approved", "Kept.")),
    ("step", "5. Made private for a week", "Kept in its maps and groups, so anyone who depends on it can say so.", None),
    ("human", "Gate 8: no objection, and a fresh export agrees?", "Candidates are worked out again from a new snapshot, "
     "and each item's backup and users are checked again just before it is deleted.", ("keep", "Objection or changed", "Kept, and reviewed again.")),
    ("step", "6. Delete run", "A dry run first, the protected list, and a results file naming every item.", None),
    ("done", "7. Confirmed", "The next run checks each item is gone from ArcGIS Online (recycle bin) and still in the Lifeboat.", None),
]

PAGE = {"ink": "var(--ink)", "ink2": "var(--ink-2)", "line": "var(--line)", "panel": "var(--panel)", "auto": "var(--current)",
        "human": "var(--maroon)", "keep": "var(--ok)", "wait": "var(--warn)", "cand": "var(--departed)", "font": "var(--sans)"}
FILE = {"ink": "#1b1d1c", "ink2": "#555a57", "line": "#c9ccc8", "panel": "#ffffff", "auto": "#2a78d6", "human": "#500000",
        "keep": "#2f6b3f", "wait": "#8a5a00", "cand": "#eb6834", "font": "Segoe UI, system-ui, sans-serif"}

W, MX, MW, SX, SW = 900, 30, 430, 560, 310
LINE, PAD, GAP = 16, 10, 26


def esc(s):
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def box(x, y, w, title, body, stroke, c, fill=None, width=1.5, dash=""):
    lines = textwrap.wrap(body, int(w / 6.6))
    h = PAD * 2 + LINE + 4 + LINE * len(lines)
    out = [f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="8" fill="{fill or c["panel"]}" stroke="{stroke}" '
           f'stroke-width="{width}"{dash}/>',
           f'<text x="{x + 12}" y="{y + PAD + 12}" font-weight="700" font-size="13.5" fill="{c["ink"]}">{esc(title)}</text>']
    out += [f'<text x="{x + 12}" y="{y + PAD + 12 + 4 + LINE * (i + 1)}" font-size="12" fill="{c["ink2"]}">{esc(t)}</text>'
            for i, t in enumerate(lines)]
    return out, h


def svg(c, page):
    parts, y = [], 20
    legend = [("auto", "Automatic step or check"), ("human", "The maintainer decides"), ("keep", "Kept: nothing is deleted"),
              ("wait", "Waits"), ("cand", "Candidate")]
    lx = MX
    for k, label in legend:
        parts.append(f'<rect x="{lx}" y="{y}" width="14" height="14" rx="3" fill="none" stroke="{c[k]}" stroke-width="2.5"/>'
                     f'<text x="{lx + 20}" y="{y + 11.5}" font-size="12" fill="{c["ink2"]}">{label}</text>')
        lx += 22 + len(label) * 6.6 + 18
    y += 40
    prev_bottom, prev_kind = None, None
    for kind, title, body, side in FLOW:
        stroke = {"step": c["auto"], "gate": c["auto"], "lookup": c["human"], "human": c["human"], "candidate": c["cand"],
                  "done": c["keep"]}[kind]
        width = 3 if kind in ("gate", "human", "candidate") else 1.5
        dash = ' stroke-dasharray="6 4"' if kind == "lookup" else ""
        b, hb = box(MX, y, MW, title, body, stroke, c, width=width, dash=dash)
        h = hb
        if prev_bottom is not None:
            parts.append(f'<line x1="{MX + MW / 2}" y1="{prev_bottom}" x2="{MX + MW / 2}" y2="{y - 2}" stroke="{c["ink2"]}" '
                         f'stroke-width="1.5" marker-end="url(#arrow{"p" if page else "f"})"/>')
            parts.append(f'<text x="{MX + MW / 2 + 8}" y="{(prev_bottom + y) / 2 + 4}" font-size="11" fill="{c["ink2"]}">'
                         f'{"yes" if prev_kind in ("gate", "human") else ""}</text>')
        parts += b
        if side:
            skind, stitle, sbody = side
            sb, sh = box(SX, y + 4, SW, stitle, sbody, c[skind], c, width=2)
            mid = y + min(h, sh + 8) / 2
            parts.append(f'<line x1="{MX + MW}" y1="{mid}" x2="{SX - 2}" y2="{mid}" stroke="{c[skind]}" stroke-width="1.5" '
                         f'marker-end="url(#arrow{"p" if page else "f"})"/>')
            parts.append(f'<text x="{MX + MW + 12}" y="{mid - 6}" font-size="11" fill="{c[skind]}">no</text>')
            parts += sb
            h = max(h, sh + 4)
        prev_bottom, prev_kind = y + hb, kind
        y += h + GAP
    marker = (f'<defs><marker id="arrow{"p" if page else "f"}" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" '
              f'markerHeight="7" orient="auto-start-reverse"><path d="M0,0 L10,5 L0,10 z" fill="{c["ink2"]}"/></marker></defs>')
    head = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {y}" role="img" aria-labelledby="rw-title" '
            f'font-family="{c["font"]}" style="max-width:100%;height:auto">'
            f'<title id="rw-title">How an ArcGIS Online item comes to be removed: steps and gates</title>')
    bg = "" if page else f'<rect width="{W}" height="{y}" fill="#f7f7f5"/>'
    return head + marker + bg + "".join(parts) + "</svg>"


def main():
    with open(os.path.join(REPO, "docs", "removal-workflow.svg"), "w", encoding="utf-8") as fh:
        fh.write(svg(FILE, page=False) + "\n")
    p = os.path.join(REPO, "dashboard", "full_template.html")
    s = open(p, encoding="utf-8").read()
    new, n = re.subn(r"(<!-- REMOVAL-DIAGRAM -->).*?(<!-- /REMOVAL-DIAGRAM -->)", lambda m: m.group(1) + svg(PAGE, page=True) + m.group(2),
                     s, flags=re.S)
    if n != 1:
        raise SystemExit("the REMOVAL-DIAGRAM markers are not in full_template.html once; nothing written there")
    open(p, "w", encoding="utf-8").write(new)
    print("wrote docs/removal-workflow.svg and the page's copy")


if __name__ == "__main__":
    main()
