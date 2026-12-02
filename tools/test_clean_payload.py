"""Release payloads keep runtime/legal files and omit obsolete docs/tests."""
import importlib.util,tempfile
from pathlib import Path
from zipfile import ZipFile
spec=importlib.util.spec_from_file_location('builder',Path(__file__).with_name('build_overrides.py'));builder=importlib.util.module_from_spec(spec);spec.loader.exec_module(builder)
with tempfile.TemporaryDirectory() as tmp:
 root=Path(tmp);builder.ROOT=root;builder.PACKAGES=root/'packages';builder.OVERRIDES=root/'overrides'
 for aid in sorted(builder.CLEAN_ADDONS):
  folder=builder.PACKAGES/aid;folder.mkdir(parents=True)
  with ZipFile(folder/(aid+'-1.0.zip'),'w') as z:
   for name,data in {'addon.xml':f'<addon id="{aid}" version="1.0"/>','runtime.py':'pass','README.txt':'old','changelog.txt':'old','notes.md':'old','tools/test.py':'pass','LICENSE.txt':'legal','fonts/font_license.txt':'legal','__pycache__/bad.pyc':'bad'}.items():z.writestr(aid+'/'+name,data)
  override=builder.OVERRIDES/aid;override.mkdir(parents=True);(override/'README.txt').write_text('must not return')
  retired=sorted(builder.RETIRED.get(aid,set()))
  if retired:
   p=override/retired[0];p.parent.mkdir(parents=True,exist_ok=True);p.write_text('must not return')
  builder.build(aid,'1.1')
  with ZipFile(folder/(aid+'-1.1.zip')) as z:
   names=set(z.namelist());assert z.testzip() is None
   assert names=={aid+'/'+n for n in ('addon.xml','runtime.py','LICENSE.txt','fonts/font_license.txt')},names
print('PASS: clean skin/TV/Hybrid payloads, legal files retained, retired overrides cannot return')
