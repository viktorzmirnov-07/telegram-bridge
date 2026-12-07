"""Owner-only generation choices, sourced from Bridge's installed T2I catalog."""
from copy import deepcopy
from dataclasses import dataclass
import json
import math
import re
import time

DEFAULT={
    'model':'sick-ollie','modelLabel':'Sick Ollie',
    'workflow':'T2I-Lustify-P4','workflowLabel':'Realistic Good Girl',
    'loraWeights':{'GoodGirl':1.0},'triggers':['rggl']
}


def default():return deepcopy(DEFAULT)

RATIOS=['1:1','4:3','3:4','16:9','9:16','3:2','2:3']
TIERS={1024:'Standard',1280:'Detailed',1536:'Large'}

def dimensions(current,kind,value):
    result=deepcopy(current)
    if kind=='ratio' and value in RATIOS:result['aspectRatio']=value
    elif kind=='quality' and value.isdigit() and int(value) in TIERS:result['quality']=int(value)
    else:raise ValueError('Invalid image size choice')
    a,b=map(int,result.get('aspectRatio','1:1').split(':'))
    scale=max(1,math.floor(math.sqrt(result.get('quality',1024)**2/(a*b*256))+.5))
    result.update(width=a*16*scale,height=b*16*scale)
    return result


def recipe(generation):
    return 'KREA 2 · '+generation['modelLabel']+' + '+generation['workflowLabel']


@dataclass
class Panel:
    text:str
    buttons:list
    message_id:int|None=None

    def markup(self):
        return json.dumps({'inline_keyboard':[[{'text':label,'callback_data':data} for label,data in row] for row in self.buttons]})


class Catalog:
    def __init__(self,fetch):
        self.fetch=fetch;self.data=None;self.updated=0

    def read(self):
        if self.data is not None and time.monotonic()-self.updated<30:return self.data
        models=self.fetch('/api/t2i-checkpoints')
        packed=self.fetch('/api/t2i-routes?compact=true')
        bases=packed['bases'];self.packed=packed
        # These are base-only routes, never arbitrary effect combinations.
        models=[{'id':m['id'],'label':m['label'],'installed':bool(m['installed'])} for m in models if re.fullmatch(r'[a-z0-9-]{1,32}',m['id'])]
        workflows=[]
        for base in bases:
            if base.get('extraLoras') or not re.fullmatch(r'T2I-[A-Za-z0-9-]{1,40}',base['id']):continue
            weights={l['key']:float(l['strength']) for l in base['loras']}
            if not all(math.isfinite(w) for w in weights.values()):continue
            # Body/anatomy trigger lists are optional cues, not instructions to add nudity.
            triggers=['rggl'] if base.get('baseId')=='GoodGirl' else []
            workflows.append({'id':base['id'],'label':base.get('baseLabel') or base['label'],'weights':weights,'triggers':triggers})
        if not models or not workflows:raise ValueError('Empty Bridge base catalog')
        self.data={'models':models,'workflows':workflows};self.updated=time.monotonic()
        return self.data

    def select(self,current,kind,identity):
        data=self.read()
        model=next((m for m in data['models'] if m['id']==(identity if kind=='model' else current['model'])),None)
        workflow=next((w for w in data['workflows'] if w['id']==(identity if kind=='workflow' else current['workflow'])),None)
        if not model or not model['installed'] or not workflow:raise ValueError('That model or workflow is unavailable. Choose an installed option.')
        return {**current,'model':model['id'],'modelLabel':model['label'],'workflow':workflow['id'],'workflowLabel':workflow['label'],
                'loraWeights':workflow['weights'],'triggers':workflow['triggers']}

    def panel(self,current,section='home',message_id=None,note=None):
        if section in ('ratios','quality'):
            options=[(r,'ratio',r) for r in RATIOS] if section=='ratios' else [(label,'quality',str(size)) for size,label in TIERS.items()]
            rows=[[(label,'settings:'+kind+':'+value)] for label,kind,value in options]
            rows.append([('‹ Image settings','settings:home')])
            return Panel('Choose aspect ratio' if section=='ratios' else 'Choose image quality / resolution',rows,message_id)
        if section in ('models','workflows'):
            data=self.read();kind='model' if section=='models' else 'workflow';rows=[]
            for option in data[section]:
                if section=='models' and not option['installed']:continue
                rows.append([(('✓ ' if current[kind]==option['id'] else '')+option['label'],f'settings:{kind}:{option["id"]}')])
            rows.append([('‹ Settings','settings:home')])
            return Panel('Choose your base '+('model' if kind=='model' else 'workflow'),rows,message_id)
        text='⚙ Image settings · only your account\n\nBase model: '+current['modelLabel']+'\nBase workflow: '+current['workflowLabel']+f"\nSize: {current.get('width',1024)} × {current.get('height',1024)}"+'\n\nApplies to your next Prompt and Chat requests. Each queued request keeps the settings it was sent with.'
        if note:text+='\n\n'+note
        rows=[[('Base model · '+current['modelLabel'],'settings:models')],
              [('Base workflow · '+current['workflowLabel'],'settings:workflows')],
              [('Aspect · '+current.get('aspectRatio','1:1'),'settings:ratios'),('Quality · '+TIERS[current.get('quality',1024)],'settings:quality')],
              [('Done','settings:done')]]
        return Panel(text,rows,message_id)
