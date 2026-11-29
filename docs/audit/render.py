"""Render the audit tracker from backlog.json; no dependencies or model calls."""
import json
from pathlib import Path
from html import escape
from collections import Counter
root = Path(__file__).resolve().parent
data = json.loads((root / 'backlog.json').read_text())
bugs, ideas, candidates = (data[k] for k in ('bugs', 'ideas', 'candidates'))
def md(s): return str(s).replace('|', '&#124;').replace('\n', ' ')
def table(rows, keys):
    return '\n'.join(['| '+' | '.join(keys)+' |','| '+' | '.join('---' for _ in keys)+' |']+['| '+' | '.join(md(r.get(k,'')) for k in keys)+' |' for r in rows])
summary=f"{len(bugs)} tracked findings · {len(ideas)} ranked ideas · {len(candidates)} raw finder candidates"
head=f"""# AI Group Chat audit tracker

Baseline: `{data['baseline']}` · {data['date']}

![Audit overview](overview.svg)

**{summary}**

[Visual dashboard](dashboard.html) · [Machine-readable backlog](backlog.json) · [Review workflow](WORKFLOW.md) · [Architecture decisions](ARCHITECTURE-DECISIONS.md)

Audit coverage: 6 of 10 slices finished according to the original review. The candidate inventory is extracted from completed finder records; it is not deduplicated semantically and does not represent confirmed defects. Source line numbers refer to the audit baseline.

## Priority findings

"""
(root/'README.md').write_text(head+table(bugs,['id','priority','status','severity','file','line','title','evidence'])+'\n\n## Ranked improvements\n\n'+table(ideas,['id','rank','impact','effort','phase','status','title','rationale'])+'\n\n## Finder candidate inventory\n\n'+table(candidates,['id','severity','file','line','title','status'])+'\n')
def html_table(rows,keys):
    return '<div class="scroll"><table><thead><tr>'+''.join('<th>'+escape(k)+'</th>' for k in keys)+'</tr></thead><tbody>'+''.join('<tr>'+''.join('<td>'+escape(str(r.get(k,'')))+'</td>' for k in keys)+'</tr>' for r in rows)+'</tbody></table></div>'
counts=Counter(r['status'] for r in bugs)
fixed=counts.get('fixed and tested',0)
cards=[('Audit coverage','6 / 10'),('Confirmed in original audit','11'),('Fixed and tested',str(fixed)),('Ranked improvements',str(len(ideas))),('Finder candidates',str(len(candidates)))]
svg=['<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 900 350"><rect width="900" height="350" rx="18" fill="#101827"/><g font-family="system-ui,sans-serif" fill="#edf2ff"><text x="28" y="42" font-size="26" font-weight="700">AI Group Chat • audit overview</text>']
for i,(label,value) in enumerate(cards):
    x=28+(i%3)*290;y=65+(i//3)*113
    svg.append(f'<rect x="{x}" y="{y}" width="264" height="96" rx="12" fill="#1f3046"/><text x="{x+14}" y="{y+26}" font-size="15">{escape(label)}</text><text x="{x+14}" y="{y+70}" font-size="34" font-weight="700">{escape(value)}</text>')
svg.append('<rect x="28" y="304" width="844" height="12" rx="6" fill="#34445b"/><rect x="28" y="304" width="506.4" height="12" rx="6" fill="#4ac9a0"/><text x="28" y="337" font-size="13">Original audit coverage: 60% • candidates are not confirmed defects</text></g></svg>')
(root/'overview.svg').write_text(''.join(svg))
page='<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>AIGC audit dashboard</title><style>body{background:#101827;color:#edf2ff;font:15px system-ui;margin:0;padding:20px}main{max-width:1280px;margin:auto}h1,h2{margin:24px 0 12px}img{width:100%;max-width:900px}a{color:#73dbbd}input{box-sizing:border-box;width:100%;padding:12px;background:#1f3046;color:white;border:1px solid #64748b;border-radius:8px}.scroll{overflow-x:auto}table{border-collapse:collapse;width:100%;background:#172438}td,th{padding:9px;border-bottom:1px solid #33445b;text-align:left;vertical-align:top}th{color:#73dbbd}td:last-child{min-width:220px}nav{display:flex;gap:18px;flex-wrap:wrap}small{color:#b3c1d3}</style><main><h1>Audit backlog</h1><img src="overview.svg" alt="Audit summary statistics"><p>'+escape(summary)+'</p><nav><a href="#bugs">Priority findings</a><a href="#ideas">Ranked improvements</a><a href="#candidates">Finder candidates</a><a href="README.md">Markdown tracker</a><a href="ARCHITECTURE-DECISIONS.md">Architecture decisions</a></nav><p><small>Original audit baseline; untriaged candidates are not confirmed defects.</small></p><input id="q" placeholder="Filter by ID, priority, file, topic or status" aria-label="Filter audit rows"><h2 id="bugs">Priority findings</h2>'+html_table(bugs,['id','priority','status','severity','file','line','title','evidence'])+'<h2 id="ideas">Ranked improvements</h2>'+html_table(ideas,['id','rank','impact','effort','phase','status','title','rationale'])+'<h2 id="candidates">Finder candidates</h2>'+html_table(candidates,['id','severity','file','line','title','status'])+'''<script>document.getElementById('q').addEventListener('input',function(){const q=this.value.toLowerCase();document.querySelectorAll('tbody tr').forEach(r=>r.hidden=!r.textContent.toLowerCase().includes(q))})</script></main></html>'''
(root/'dashboard.html').write_text(page)
