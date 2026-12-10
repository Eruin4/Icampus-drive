"""Install or inspect the user's single Discord Hermes iCampus schedule."""
import argparse
import json
import re
from plugins.icampus.icampus import PROJECT, write
from plugins.icampus.icampus_hermes import SYSTEM as PROMPT
from plugins.icampus.runtime import LAUNCHER, ROOT
from hermes_constants import get_hermes_home
from cron.jobs import get_job, update_job, trigger_job

JOB_ID='9ac94e057587'

def main():
    p=argparse.ArgumentParser();p.add_argument('--install',action='store_true');p.add_argument('--trigger',action='store_true');a=p.parse_args()
    home=get_hermes_home();job=get_job(JOB_ID)
    if not job:raise RuntimeError('Expected existing iCampus job is missing; inspect before installing')
    if a.install:
        cfg=home/'config.yaml';text=cfg.read_text()
        write(PROJECT/'state/icampus/schedule-before.json',job)
        before=PROJECT/'state/icampus/hermes-config-before.yaml'
        if not before.exists():write(before,text)
        import yaml
        parsed=yaml.safe_load(text)
        if not isinstance(parsed.get('cron',{}),dict):raise RuntimeError('Unexpected cron config type')
        text=re.sub(r'^timezone:.*$', 'timezone: Asia/Seoul',text,flags=re.M)
        if not re.search(r'^timezone:',text,re.M):text+='\ntimezone: Asia/Seoul\n'
        if re.search(r'^  script_timeout_seconds:',text,re.M):
            text=re.sub(r'^  script_timeout_seconds:.*$','  script_timeout_seconds: 2400',text,flags=re.M)
        elif re.search(r'^cron:\s*$',text,re.M):text=re.sub(r'^cron:\s*$', 'cron:\n  script_timeout_seconds: 2400',text,count=1,flags=re.M)
        else:text+='\ncron:\n  script_timeout_seconds: 2400\n'
        checked=yaml.safe_load(text)
        assert checked['timezone']=='Asia/Seoul' and checked['cron']['script_timeout_seconds']==2400
        write(cfg,text)
        wrapper=home/'scripts/icampus-daily.sh'
        import shlex
        write(wrapper,'#!/bin/bash\nset -eu\ncd '+shlex.quote(str(ROOT))+'\nexec '+shlex.quote(str(LAUNCHER))+' -m plugins.icampus.icampus_briefing "$@"\n')
        job=update_job(JOB_ID,{'name':'iCampus 오늘·7일 알림','prompt':PROMPT,
            'schedule':'0 8 * * *','enabled':True,'state':'scheduled','paused_at':None,'paused_reason':None,
            'no_agent':True,'script':'icampus-daily.sh','deliver':'discord:1488221569976242246','origin':None,'workdir':None,
            'model':'kingogpt','provider':'custom','base_url':'http://127.0.0.1:8000/v1','enabled_toolsets':[],
            'skills':[],'skill':None,'context_from':None})
    if a.trigger:
        if not job.get('no_agent') or job.get('script')!='icampus-daily.sh' or job.get('deliver')!='discord:1488221569976242246':
            raise RuntimeError('Refusing to trigger an unconfigured job')
        job=trigger_job(JOB_ID)
    print(json.dumps({k:job.get(k) for k in ('id','name','schedule','next_run_at','last_run_at','last_status','last_error','enabled','state','no_agent','script','deliver')},ensure_ascii=False,indent=2))

if __name__=='__main__':main()
