"""Per-request LoRAs and scene-scoped pickers; never global generation settings."""
from copy import deepcopy
import math
import os
from pathlib import Path
import re
import time

from bot_settings import Panel
from bot_paths import DATA_DIR

MODELS = Path(os.environ.get("TELEGRAM_BRIDGE_LORA_DIR", DATA_DIR / "loras"))
PAGE_SIZE=6


def summary(generation):
    items=generation.get('loraChoices',{})
    labels=generation.get('loraLabels',{})
    return ', '.join(f'{labels.get(k,k)} {v:g}' if v else f'{labels.get(k,k)} off' for k,v in items.items()) or 'Workflow defaults'


class Catalog:
    def __init__(self,bases,installed=None):
        self.bases=bases;self.installed=installed or (lambda filename:(MODELS/filename).is_file())
        self.data=None;self.updated=0

    def read(self):
        if self.data is not None and time.monotonic()-self.updated<30:return self.data
        self.bases.read();packed=self.bases.packed
        options={}
        for index,effect in enumerate(packed.get('effects',[])):
            lora=effect['lora'];key=effect['key']
            options[key]=dict(key=key,label=re.sub(r'(?<=[a-z])(?=[A-Z])',' ',key),
                              strength=float(lora['strength']),installed=self.installed(lora['filename']),
                              bit=1<<index,triggers=effect.get('triggerWords',[]))
        for extra in self.bases.fetch('/api/t2i-extra-loras'):
            options[extra['key']]=dict(key=extra['key'],label=extra['label'],strength=float(extra['strength']),
                                       installed=bool(extra['installed']),bit=0,triggers=extra.get('triggerWords',[]))
        options={k:v for k,v in options.items() if re.fullmatch(r'[A-Za-z0-9-]{1,32}',k) and math.isfinite(v['strength'])}
        routes={(packed['bases'][int(base)]['id'],int(mask)):identity for identity,base,mask in packed.get('options',[])}
        self.data=dict(options=options,routes=routes);self.updated=time.monotonic()
        return self.data

    def compose(self,base,choices):
        result=deepcopy(base)
        if not choices:return result
        data=self.read();options=data['options'];weights=dict(base['loraWeights']);mask=0;extras=[];triggers=list(base['triggers'])
        for key,value in choices.items():
            option=options.get(key)
            if not option or not isinstance(value,(int,float)) or isinstance(value,bool) or not math.isfinite(value) or not -2<=value<=2:
                raise ValueError('Unknown LoRA or invalid strength')
            if value and not option['installed']:raise ValueError('A selected LoRA is no longer installed')
            weights[key]=value
            if key in base['loraWeights']:
                if not value and key=='GoodGirl':triggers=[t for t in triggers if t!='rggl']
                continue  # Override the base weight without loading its file twice.
            if option['bit']:
                if value:
                    mask|=option['bit']
                    # Multiple trigger cues describe alternatives, not a list to paste into every prompt.
                    if len(option['triggers'])==1:triggers.extend(option['triggers'])
            elif value:extras.append(key)
        if mask:
            route=data['routes'].get((base['workflow'],mask))
            if not route:raise ValueError('These LoRAs cannot be combined in this workflow')
            result['workflow']=route
        result.update(loraWeights=weights,additionalLoras=extras,triggers=list(dict.fromkeys(triggers)),
                      loraChoices=deepcopy(choices),loraLabels={k:options[k]['label'] for k in choices})
        return result

    def panel(self,base,choices,scope,token,section='page',arg='0',message_id=None,note=None):
        data=self.read();options=data['options']
        prefix=f'loras:{token}:'
        active={**base['loraWeights'],**choices}
        header='🧩 LoRAs · '+('this Chat scene' if scope=='chat' else 'next Prompt image')
        explanation=('Kept through revisions. New chat resets them.' if scope=='chat' else 'Used once when you send your next prompt, then reset.')
        description=summary(dict(loraChoices=choices,loraLabels={k:v['label'] for k,v in options.items()}))
        text=header+'\n\n'+explanation+'\nBase workflow: '+base['workflowLabel']+'\nOverrides: '+description
        rows=[]
        if section=='item':
            option=options[arg];value=active.get(arg,0)
            text+='\n\n'+option['label']+f' · {value:g}'+(' (base workflow LoRA)' if arg in base['loraWeights'] else '')
            if option['triggers']:text+='\nPrompt cues: '+', '.join(option['triggers'])
            rows.append([('Disable' if value else 'Enable',prefix+'toggle:'+arg)])
            rows.append([('− 0.1',prefix+'down:'+arg),('+ 0.1',prefix+'up:'+arg)])
            rows.append([('Reset strength',prefix+'reset:'+arg)])
            rows.append([('‹ All LoRAs',prefix+'page:0')])
        else:
            available=sorted((v for k,v in options.items() if v['installed'] or k in choices),
                             key=lambda v:(not bool(active.get(v['key'],0)),v['label'].casefold()))
            pages=max(1,(len(available)+PAGE_SIZE-1)//PAGE_SIZE);page=max(0,min(int(arg),pages-1))
            text+=f'\n\nChoose a LoRA to enable it or adjust its strength.\nPage {page+1} / {pages}'
            for item in available[page*PAGE_SIZE:(page+1)*PAGE_SIZE]:
                key=item['key'];value=active.get(key,0)
                label=('✓ ' if value else '')+item['label']+(f' · {value:g}' if value else '')
                rows.append([(label,prefix+'item:'+key)])
            nav=[]
            if page:nav.append(('‹ Previous',prefix+f'page:{page-1}'))
            if page+1<pages:nav.append(('Next ›',prefix+f'page:{page+1}'))
            if nav:rows.append(nav)
        rows.append([('Reset to workflow defaults',prefix+'clear:0')])
        rows.append([('Done',prefix+'done:0')])
        if note:text+='\n\n'+note
        return Panel(text,rows,message_id)

    def change(self,base,choices,action,key):
        options=self.read()['options'];option=options[key];result=dict(choices)
        current=result.get(key,base['loraWeights'].get(key,0));default=option['strength'] or 1.0
        if action=='toggle':value=0 if current else default
        elif action=='reset':value=base['loraWeights'].get(key,default)
        else:value=round(max(-2,min(2,current+(.1 if action=='up' else -.1))),2)
        if (key in base['loraWeights'] and value==base['loraWeights'][key]) or (key not in base['loraWeights'] and value==0):
            result.pop(key,None)
        else:result[key]=value
        self.compose(base,result)  # Validate combinations before saving.
        return result
