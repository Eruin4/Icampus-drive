import unittest
import json
import tempfile
from pathlib import Path
from unittest.mock import patch
from plugins.icampus import icampus_briefing
from plugins.icampus.icampus_briefing import context

class BriefingTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        timetable = Path(temp) / 'timetable.json'
        busy = {day: [] for day in ('mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun')}
        busy['mon'] = [{'title': '알고리즘개론'}]
        busy['wed'] = [{'title': title} for title in ('확률과랜덤프로세스', '자료구조개론', '시스템프로그램')]
        timetable.write_text(json.dumps({'busy': busy}), encoding='utf-8')
        self.enterContext(patch.object(icampus_briefing, 'TIMETABLE', timetable))

    def data(self):
        return {'checked_at':'2026-09-20T23:30:00+09:00','status':'collected','gaps':[],
                'courses':[{'id':1,'name':'과목'}], 'coverage':[],
                'items':[{'id':'1:announcement:2','body':'9월 21일까지 제출','url':'https://canvas.skku.edu/courses/1','token':'hidden'}]}
    def test_week_is_calendar_week_in_korea(self):
        result=context(self.data(),[])
        self.assertEqual((result['week_start'],result['week_end']),('2026-09-14','2026-09-20'))
        self.assertEqual(result['class_schedule']['today_classes'],[])
        self.assertEqual(result['class_schedule']['next_class_date'],'2026-09-21')
        self.assertEqual(result['class_schedule']['next_classes'][0]['title'],'알고리즘개론')
    def test_today_classes_follow_user_timetable(self):
        data={**self.data(),'checked_at':'2026-09-23T08:00:00+09:00'}
        schedule=context(data,[])['class_schedule']
        self.assertEqual([x['title'] for x in schedule['today_classes']],
                         ['확률과랜덤프로세스','자료구조개론','시스템프로그램'])
    def test_all_bodies_and_source_links_preserved(self):
        data=self.data();result=context(data,[])
        self.assertEqual(len(result['items']),len(data['items']))
        self.assertEqual(result['items'][0]['body'],data['items'][0]['body'])
        self.assertEqual(result['items'][0]['url'],data['items'][0]['url'])
        self.assertNotIn('token',result['items'][0])
    def test_failed_or_incomplete_results_rejected(self):
        for overrides in ({'status':'partial'},{'gaps':[{'reason':'HTTP 500'}]}):
            with self.assertRaises(ValueError):context({**self.data(),**overrides},[])
