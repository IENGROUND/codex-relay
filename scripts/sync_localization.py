"""Synchronize the embedded language catalogs. Run before building after catalog edits."""
from pathlib import Path
import json
import argparse
root=Path(__file__).resolve().parent.parent
catalogs = {lang: json.loads((root/f'locales/{lang}.json').read_text()) for lang in ('en', 'ko')}
if not catalogs['en'].keys() <= catalogs['ko'].keys():
    raise SystemExit('Missing Korean translations')
p=root/'macos/Localization.swift';source=p.read_text()
a=source.index('    static let catalogs:');b=source.index('    static var catalog:',a)
entries = []
for lang, catalog in catalogs.items():
    rows = ',\n'.join('            '+json.dumps(k,ensure_ascii=False)+': '+json.dumps(v,ensure_ascii=False) for k,v in catalog.items())
    entries.append(f'        "{lang}": [\n{rows}\n        ]')
updated=source[:a]+'    static let catalogs:[String:[String:String]] = [\n'+',\n'.join(entries)+'\n    ]\n'+source[b:]
parser=argparse.ArgumentParser();parser.add_argument('--check',action='store_true');args=parser.parse_args()
if args.check:
 if updated != source:raise SystemExit('Embedded catalog differs. Run scripts/sync_localization.py')
else:p.write_text(updated)
