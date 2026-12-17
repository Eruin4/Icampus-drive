import unittest
import json
import os
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from plugins.icampus import icampus_hermes
from plugins.icampus.icampus_hermes import compact,SYSTEM,finish_answer,validate_result

class HermesBriefingTests(unittest.TestCase):
    def test_authentication_failure_is_actionable_without_private_text(self):
        for error in (
            'Token capture failed (AuthenticationError). secret-value',
            'KingoGPT authentication failed after browser login. secret-value',
        ):
            with self.subTest(error=error), self.assertRaises(RuntimeError) as caught:
                validate_result({'completed': False, 'failed': True, 'error': error})
            self.assertIn('로그인·인증 갱신 실패', str(caught.exception))
            self.assertNotIn('secret-value', str(caught.exception))

    def test_failed_generation_reports_upstream_cause_without_private_text(self):
        result = {'completed': False, 'failed': True,
                  'error': "Server error '500 Internal Server Error' secret-value",
                  'final_response': 'Could not import optional image tool'}
        with self.assertRaises(RuntimeError) as caught:
            validate_result(result)
        self.assertIn('HTTP 500', str(caught.exception))
        self.assertIn('hermes-result.json', str(caught.exception))
        self.assertNotIn('secret-value', str(caught.exception))
        self.assertNotIn('image tool', str(caught.exception))

    def test_failed_flag_wins_over_completed_and_partial_answer(self):
        with self.assertRaises(RuntimeError):
            validate_result({'completed': True, 'failed': True,
                             'final_response': '오늘 이번 주 ☐ partial'})

    def test_success_still_requires_checklist_content(self):
        answer = '오늘 할 일 / 앞으로 7일 / 주요 변경\n☐ 과목 확인'
        self.assertEqual(validate_result({'completed': True, 'final_response': answer}), answer)
        with self.assertRaises(ValueError):
            validate_result({'completed': True, 'final_response': 'hello'})

    def test_full_source_including_completed_items_reaches_agent_once(self):
        items=[{'id':'done','body':'완료 과제 안내','site_status':'submitted','due_at':None},
               {'id':'todo','body':'이번 주까지 준비할 내용','site_status':'unknown'}]
        result=compact({'items':items,'checked_at':'2026-09-15T08:00:00+09:00'})
        self.assertEqual(len(result['items']),2)
        for old,new in zip(items,result['items']):
            self.assertEqual(old['body'],new['body'])
            self.assertEqual(old['site_status'],new['site_status'])
        self.assertNotIn('source_extractions',result)

    def test_date_and_changes_are_grounded(self):
        payload={'checked_at':'2026-09-16T08:00:00+09:00','week_start':'2026-09-14','week_end':'2026-09-20','changes':[]}
        answer=finish_answer('## 2026-09-16 (화)\n### 오늘 할 일\n없음\n### 주요 변경\n새 공지',payload)
        self.assertIn('2026-09-16 (수)',answer)
        self.assertNotIn('새 공지',answer)
        self.assertIn('없음',answer)
    def test_deadline_free_today_gets_schedule_based_recommendation(self):
        payload={'checked_at':'2026-09-23T08:00:00+09:00','week_start':'2026-09-21',
                 'week_end':'2026-09-27','changes':[],
                 'class_schedule':{'today_classes':[{'title':'자료구조개론','start':'13:30','end':'14:45'}],
                                   'next_classes':[]}}
        answer=finish_answer('## 제목\n### 오늘 할 일\n오늘 마감 없음\n### 앞으로 7일\n없음',payload)
        self.assertIn('☐ 자료구조개론 · 오늘 수업 내용 복습 (권장, 시간표 기준·마감 없음)',answer)
        self.assertNotIn('[원문]',answer)
    def test_existing_today_task_does_not_get_duplicate_recommendation(self):
        payload={'checked_at':'2026-09-23T08:00:00+09:00','week_start':'2026-09-21',
                 'week_end':'2026-09-27','changes':[],
                 'class_schedule':{'today_classes':[{'title':'자료구조개론'}]}}
        answer=finish_answer('## 제목\n### 오늘 할 일\n☐ 자료구조개론 · 과제 시작\n### 앞으로 7일\n없음',payload)
        self.assertEqual(answer.count('☐ 자료구조개론'),1)


class BoundedBriefingTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(icampus_hermes, 'PROJECT', self.root))
        self.enterContext(patch.dict(os.environ))
        self.calls = []
        self.responses = []
        calls, responses = self.calls, self.responses

        class FakeAgent:
            valid_tool_names = []

            def __init__(self, **kwargs):
                pass

            def run_conversation(self, content):
                calls.append((self._build_system_prompt(), content))
                if responses:
                    return responses.pop(0)
                return {'completed':True, 'final_response':'오늘 할 일\n☐ 과목 확인\n앞으로 7일\n주요 변경'}

            def close(self):
                pass

        self.enterContext(patch.dict('sys.modules', {'run_agent':SimpleNamespace(AIAgent=FakeAgent)}))

    def payload(self, items):
        return {'checked_at':'2026-10-20T08:00:00+09:00',
                'week_start':'2026-10-19', 'week_end':'2026-10-25',
                'items':items, 'changes':[], 'courses':[{'id':1, 'name':'과목'}]}

    def test_small_collection_uses_one_request_with_original_sources(self):
        payload = self.payload([{'id':'todo', 'body':'10월 25일까지 제출'}])
        icampus_hermes.compose(payload)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(json.loads(self.calls[0][1]), compact(payload))

    def test_large_collection_preserves_every_body_and_bounds_each_request(self):
        # Non-BMP characters count twice at the upstream JavaScript validator.
        items = [{'id':str(i), 'body':'📚' * 30_000, 'url':f'https://example.com/{i}'}
                 for i in range(4)]
        payload = self.payload(items)
        answer = icampus_hermes.compose(payload)
        source_calls = [(s,c) for s,c in self.calls if s == icampus_hermes.BATCH_SYSTEM]
        collected = [item for _,content in source_calls for item in json.loads(content)['items']]
        self.assertEqual(collected, items)
        self.assertGreater(len(source_calls), 1)
        for system,content in self.calls:
            self.assertLessEqual(icampus_hermes.request_size(system,content), icampus_hermes.REQUEST_LIMIT)
        final = json.loads(self.calls[-1][1])
        self.assertEqual(len(final['source_checklists']), len(source_calls))
        self.assertEqual(final['courses'], payload['courses'])
        self.assertEqual((self.root/'state/icampus/checklist-latest.md').read_text(), answer+'\n')

    def test_failed_batch_preserves_previous_checklist_and_stops(self):
        root = self.root/'state/icampus'
        root.mkdir(parents=True)
        (root/'checklist-latest.md').write_text('previous successful checklist')
        self.responses.append({'completed':False, 'failed':True, 'error':'HTTP 400'})
        payload = self.payload([{'id':str(i), 'body':'a' * 80_000} for i in range(2)])
        with self.assertRaisesRegex(RuntimeError, 'HTTP 400'):
            icampus_hermes.compose(payload)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual((root/'checklist-latest.md').read_text(), 'previous successful checklist')
        self.assertTrue(json.loads((root/'hermes-result.json').read_text())['failed'])

    def test_large_intermediate_results_are_merged_within_the_same_limit(self):
        payload = self.payload([{'id':str(i), 'body':'a' * 4500} for i in range(4)])
        for text in ['source notes ' + 'x' * 2500] * 4 + ['merged notes ' + 'y' * 1500] * 2:
            self.responses.append({'completed':True, 'final_response':text})
        with patch.object(icampus_hermes, 'REQUEST_LIMIT', 7000):
            icampus_hermes.compose(payload)
            self.assertEqual(len(self.calls), 7)
            for system,content in self.calls:
                self.assertLessEqual(icampus_hermes.request_size(system,content), 7000)
        final = json.loads(self.calls[-1][1])
        self.assertEqual(len(final['source_checklists']), 2)
        self.assertTrue(all(note.startswith('merged notes') for note in final['source_checklists']))

    def test_oversized_single_item_is_never_silently_truncated(self):
        payload = self.payload([{'id':'long', 'body':'a' * 150_000}])
        with self.assertRaisesRegex(ValueError, '단일 자료'):
            icampus_hermes.compose(payload)
        self.assertEqual(self.calls, [])

    def test_synthesis_keeps_exams_and_distinct_lectures_with_one_shared_url(self):
        exam = 'https://example.com/discussion_topics/1'
        learning = 'https://example.com/courses/1/external_tools/297'
        payload = self.payload([
            {'id':'lecture-1', 'title':'강의 1', 'url':learning},
            {'id':'lecture-2', 'title':'강의 2', 'url':learning},
        ])
        answer = (f'### 오늘 할 일\n- ☐ 과목 · 시험 예습 (권장) · [원문]({exam})\n'
                  f'### 앞으로 7일\n- ☐ 과목 · 강의 1 수강 · 10/22 23:59 · [원문]({learning})\n'
                  '### 주요 변경\n없음')
        notes = (f'### 앞으로 7일\n- ☐ 과목 · 중간고사 응시 · 10/21 10:35 · [원문]({exam})\n'
                 f'- ☐ 과목 · 강의 1 수강 · 10/22 23:59 · [원문]({learning})\n'
                 f'- ☐ 과목 · 강의 2 수강 · 10/22 23:59 · [원문]({learning})')
        merged = icampus_hermes.restore_missing_tasks(answer, [notes, notes], payload)
        self.assertEqual(merged.count('중간고사 응시'), 1)
        self.assertEqual(merged.count('강의 1 수강'), 1)
        self.assertEqual(merged.count('강의 2 수강'), 1)
        self.assertIn('10/21 10:35', merged.split('### 앞으로 7일')[1])

    def test_general_learning_plan_is_not_duplicated_by_a_paraphrased_note(self):
        url = 'https://example.com/courses/1/external_tools/297'
        answer = f'### 주요 변경\n- ☐ 과목 · 미완료 자료 학습 계획 · [원문]({url})'
        note = f'### 주요 변경\n- ☐ 과목 · 미완료 자료 학습 계획 수립 · [원문]({url})'
        self.assertEqual(icampus_hermes.restore_missing_tasks(answer, [note], self.payload([])), answer)


class RollingAlertTests(unittest.TestCase):
    def payload(self, checked_at='2026-11-15T08:00:00+09:00', items=None):
        return {'checked_at':checked_at, 'items':items or [], 'changes':[]}

    def test_sunday_window_includes_next_week_in_korea(self):
        payload = self.payload('2026-11-14T23:30:00Z')
        start, end = icampus_hermes.alert_window(payload)
        self.assertEqual((str(start), str(end)), ('2026-11-15', '2026-11-21'))
        for text in ('11/15 23:59', '2026-11-16', '11월 21일'):
            self.assertTrue(icampus_hermes.has_upcoming_date(text, payload), text)
        for text in ('11/14 23:59', '11/22', '2025-11-16', '미확인', '예제 6.3',
                     '[원문](https://example.com/11/16)'):
            self.assertFalse(icampus_hermes.has_upcoming_date(text, payload), text)
        answer = finish_answer('## 제목\n### 오늘 할 일\n없음\n### 앞으로 7일\n없음', payload)
        self.assertIn('11/15~11/21', answer)
        self.assertNotIn('이번 주', answer)

    def test_window_crosses_year_and_rejects_old_explicit_year(self):
        payload = self.payload('2026-12-30T08:00:00+09:00')
        for text in ('12/31', '01/01', '2027-01-05'):
            self.assertTrue(icampus_hermes.has_upcoming_date(text, payload), text)
        for text in ('12/29', '01/06', '2026-01-01', '2025-12-31'):
            self.assertFalse(icampus_hermes.has_upcoming_date(text, payload), text)

    def test_only_imminent_unfinished_obligations_are_restored(self):
        done_url = 'https://example.com/quizzes/1'
        payload = self.payload(items=[{'id':'done','url':done_url,'site_status':'completed'},
                                     {'id':'alias','url':done_url,'site_status':'unknown'}])
        answer = '### 오늘 할 일\n없음\n### 앞으로 7일\n없음\n### 주요 변경\n없음'
        note = ('### 앞으로 7일\n'
                '- ☐ 시험 응시 · 11/16 10:00 · [원문](https://example.com/exam)\n'
                '- ☐ 먼 시험 · 12/05 18:30 · [원문](https://example.com/far)\n'
                '- ☐ 오래된 확인 · [원문](https://example.com/old)\n'
                f'- ☐ 완료 설문 · 11/15 23:59 · [원문]({done_url})\n'
                '### 주요 변경\n'
                '- ☐ 먼 일정 공지 · 12/05 · [원문](https://example.com/change)')
        result = icampus_hermes.restore_missing_tasks(answer, [note, note], payload)
        self.assertEqual(result.count('시험 응시'), 1)
        for excluded in ('먼 시험','오래된 확인','완료 설문','먼 일정 공지'):
            self.assertNotIn(excluded, result)

    def test_empty_day_is_valid_without_inventing_tasks(self):
        answer = '### 오늘 할 일\n없음\n### 앞으로 7일\n없음\n### 주요 변경\n없음'
        self.assertEqual(validate_result({'completed':True, 'final_response':answer}), answer)


    def test_completion_context_reaches_every_source_batch(self):
        done = 'https://example.com/quizzes/1'
        shared = 'https://example.com/external_tools/297'
        payload = self.payload(items=[
            {'id':'completed','url':done,'site_status':'completed','body':'a' * 70_000},
            {'id':'alias','url':done,'site_status':'unknown','body':'b' * 70_000},
            {'id':'lecture-pdf','url':shared,'site_status':'completed'}])
        batches = icampus_hermes.split_payload(compact(payload))
        self.assertGreater(len(batches), 1)
        self.assertEqual([x['id'] for b in batches for x in b['items']],
                         [x['id'] for x in payload['items']])
        for batch in batches:
            self.assertEqual(batch['completed_task_urls'], [done])


    def test_plain_headings_still_restore_missing_exam_and_get_canonical_title(self):
        payload = self.payload()
        answer = 'Hermes 일일 알림\n오늘 할 일\n없음\n앞으로 7일\n없음\n주요 변경\n없음'
        notes = ['앞으로 7일\n☐ 시험 응시 · 11/16 10:00 · [원문](https://example.com/exam)']
        result = finish_answer(icampus_hermes.restore_missing_tasks(answer, notes, payload), payload)
        self.assertTrue(result.startswith('## 📌 2026-11-15 (일) · 11/15~11/21'))
        self.assertEqual(result.count('### 오늘 할 일'), 1)
        self.assertIn('시험 응시', result)
