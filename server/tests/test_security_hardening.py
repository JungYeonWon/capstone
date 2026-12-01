"""Security boundaries: synthetic content, isolated DB, no real provider requests."""
import json
import stat
import unittest
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED

import pymupdf
from docx import Document as Word
from fastapi import HTTPException

from app.core.ai_consent import approved_payload, authorize_payload
from app.core.config import settings
from app.models import AuthSession, ClauseReview, Template, WorkspaceState
from app.services import ai
from app.services.upload_validation import validate_upload, MAX_EXPANDED
from tests import test_security as fixtures
from tests.auth_helpers import approve


def word_bytes():
    doc = Word(); doc.add_paragraph('가상 계약 양식'); doc.add_paragraph('계약명 : ____')
    out = BytesIO(); doc.save(out); return out.getvalue()


def package(extra=()):
    out = BytesIO()
    with ZipFile(out, 'w', compression=ZIP_DEFLATED) as archive:
        archive.writestr('[Content_Types].xml', '<Types/>')
        archive.writestr('word/document.xml', '<document/>')
        for name, value in extra:
            if isinstance(name, str) and '\\' in name:
                entry = ZipInfo('placeholder'); entry.filename = name; name = entry
            archive.writestr(name, value)
    return out.getvalue()


class UploadValidationTests(unittest.TestCase):
    def check(self, data, extension='docx'):
        validate_upload(data, extension, max_file=10 * 1024 * 1024)

    def test_real_docx_and_passive_web_hyperlinks_are_accepted(self):
        self.check(word_bytes())
        self.check(package([('word/_rels/document.xml.rels', '<Relationships><Relationship Type="x/hyperlink" TargetMode="External" Target="https://example.invalid"/></Relationships>')]))

    def test_disguised_empty_and_truncated_files_are_rejected(self):
        for extension, data in [('docx', b'%PDF-test'), ('pdf', word_bytes()), ('hwp', word_bytes()), ('hwpx', b'PK\x03\x04broken'), ('txt', b'\x00secret'), ('docx', b'')]:
            with self.subTest(extension=extension), self.assertRaises(HTTPException):
                self.check(data, extension)

    def test_hidden_zip_members_must_pass_validation_too(self):
        payloads = [('../escape.xml', '<x/>'), ('C:/escape', 'x'), ('word\\escape', 'x'),
                    ('word/vbaProject.bin', b'fake macro'), ('word/embeddings/object.dat', b'embedded'),
                    ('BinData/renamed.png', bytes.fromhex('D0CF11E0A1B11AE1') + b'embedded'),
                    ('Scripts/test.js', b'alert(1)'), ('word/document.xml', '<duplicate/>'),
                    ('word/extra.xml', '<!DOCTYPE x [<!ENTITY e SYSTEM "file:///private">]><x>&e;</x>'),
                    ('word/_rels/document.xml.rels', '<Relationships><Relationship TargetMode="External" Type="x/image" Target="https://example.invalid/private"/></Relationships>'),
                    ('word/_rels/document.xml.rels', '<Relationships><Relationship TargetMode="External" Type="x/hyperlink" Target="file:///private"/></Relationships>')]
        for member in payloads:
            with self.subTest(member=member[0]), self.assertRaises(HTTPException):
                self.check(package([member]))

    def test_zip_bombs_symlinks_and_overlarge_xml_are_rejected(self):
        link = ZipInfo('word/link'); link.create_system = 3; link.external_attr = (stat.S_IFLNK | 0o777) << 16
        for extra in [[('padding.dat', b'x' * (MAX_EXPANDED + 1))], [('word/extra.xml', b'x' * (2 * 1024 * 1024 + 1))], [(link, b'../private')]]:
            with self.assertRaises(HTTPException): self.check(package(extra))
        xml = '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:gridSpan w:val="2147483647"/></w:document>'
        out = BytesIO()
        with ZipFile(out, 'w') as archive:
            archive.writestr('[Content_Types].xml', '<Types/>'); archive.writestr('word/document.xml', xml)
        with self.assertRaises(HTTPException): self.check(out.getvalue())

    def test_hwp_decompression_budget_is_checked_before_native_conversion(self):
        from tests.test_notice_files import hwp_notice
        data = hwp_notice('가' * 5000)
        with patch('app.services.upload_validation.MAX_EXPANDED', 4096):
            with self.assertRaises(HTTPException): self.check(data, 'hwp')

    def test_pdf_active_content_and_attachments_are_rejected(self):
        with pymupdf.open() as pdf:
            pdf.new_page().insert_text((50, 50), 'synthetic contract')
            self.check(pdf.tobytes(), 'pdf')
            action = pdf.get_new_xref(); pdf.update_object(action, '<< /S /JavaScript /JS (synthetic) >>')
            with self.assertRaises(HTTPException): self.check(pdf.tobytes(), 'pdf')
        with pymupdf.open() as pdf:
            pdf.new_page(); pdf.embfile_add('synthetic.txt', b'private')
            with self.assertRaises(HTTPException): self.check(pdf.tobytes(), 'pdf')


class ProviderGateTests(unittest.TestCase):
    def test_masking_covers_labeled_unformatted_accounts_and_identifiers(self):
        from app.services.document_workflow import transfer
        preview = transfer({'contract_title': '가상 회사 123-45-67890', 'notice': '계좌번호: 123456789012 / 주민번호 9001011234567', 'account_number': '123456789012'})['payload_preview']
        for secret in ('123-45-67890', '123456789012', '9001011234567'):
            self.assertNotIn(secret, preview)

    def test_approval_is_exact_single_call_and_consumed_even_on_mismatch(self):
        token = approved_payload.set(None)
        self.addCleanup(approved_payload.reset, token)
        client = Mock()
        client.chat.completions.create.return_value = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='{}'))])
        with patch.object(settings, 'OPENAI_API_KEY', 'fictional'), patch('app.services.ai._client', return_value=client) as factory:
            with self.assertRaises(HTTPException): ai._chat_json('system', 'private')
            authorize_payload('approved')
            with self.assertRaises(HTTPException): ai._chat_json('system', 'changed')
            with self.assertRaises(HTTPException): ai._chat_json('system', 'approved')
            factory.assert_not_called()
            authorize_payload('approved')
            self.assertEqual(ai._chat_json('system', 'approved'), {})
            with self.assertRaises(HTTPException): ai._chat_json('system', 'approved')
            self.assertEqual(factory.call_count, 1)

    def test_api_key_does_not_enable_implicit_provider_calls(self):
        template = SimpleNamespace(id=1, name='착수계', aliases=[], category='행정', description='private')
        with patch.object(settings, 'OPENAI_API_KEY', 'fictional'), patch('app.services.ai._client') as client:
            ai.map_labels([{'label': '계약명', 'context': 'private'}])
            ai.search_templates('이런 서류도 있나', [template])
            ai.generate_work_summary({'contract_title': '가상 계약', 'description': 'private'})
            client.assert_not_called()


class AccessHardeningTests(unittest.TestCase):
    setUp = fixtures.SecurityTests.setUp
    cleanup = fixtures.SecurityTests.cleanup
    document = fixtures.SecurityTests.document

    def test_legacy_ai_preview_masks_titles_and_run_sends_exact_preview(self):
        contract, doc = self.document()
        contract.contract_title = '담당자 owner@example.invalid'
        contract.description = '연락 010-1234-5678, 자료 정리'
        self.db.commit()
        body = {'operation': 'summary', 'target_id': doc.id}
        client = Mock()
        client.chat.completions.create.return_value = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='{"text":"검토용 과업 개요"}'))])
        with patch.object(settings, 'OPENAI_API_KEY', 'fictional'), patch('app.services.ai._client', return_value=client) as factory:
            preview = self.client.post('/api/v1/ai-tools/preview', headers=self.headers[0], json=body).json()
            factory.assert_not_called()
            self.assertNotIn('owner@example.invalid', preview['payload_preview'])
            self.assertNotIn('010-1234-5678', preview['payload_preview'])
            self.assertNotIn('account_number', preview['payload_preview'])
            self.assertEqual(self.client.post('/api/v1/ai-tools/run', headers=self.headers[0], json=body).status_code, 400)
            request = {**body, 'use_ai': True, 'consent_digest': preview['consent_digest']}
            response = self.client.post('/api/v1/ai-tools/run', headers=self.headers[0], json=request)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertTrue(response.json()['ai_used'])
            self.assertEqual(client.chat.completions.create.call_args.kwargs['messages'][1]['content'], preview['payload_preview'])
            # Changing the underlying source must invalidate the old digest.
            contract.description = '새 과업 범위'; self.db.commit()
            self.assertEqual(self.client.post('/api/v1/ai-tools/run', headers=self.headers[0], json=request).status_code, 400)
            self.assertEqual(factory.call_count, 1)
            # An unrelated request cannot inherit provider authorization.
            self.assertEqual(self.client.post(f'/api/v1/documents/{doc.id}/generate/work_summary', headers=self.headers[0]).status_code, 200)
            self.assertEqual(factory.call_count, 1)

    def test_private_catalog_and_hallucinated_ids_cannot_escape_search_scope(self):
        private = Template(owner_id=self.users[1].id, kind='uploaded', name='other-private@example.invalid', aliases=[], definition={}, status='ready')
        own = Template(owner_id=self.users[0].id, kind='uploaded', name='my-form@example.invalid', aliases=[], definition={}, status='ready')
        self.db.add_all([private, own]); self.db.commit()
        body = {'operation': 'search', 'query': '필요한 서류', 'use_ai': True}
        client = Mock()
        client.chat.completions.create.return_value = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps({'ids': [private.id, own.id, own.id, 999999]})))])
        with patch.object(settings, 'OPENAI_API_KEY', 'fictional'), patch('app.services.ai._client', return_value=client):
            p = self.client.post('/api/v1/ai-tools/preview', headers=self.headers[0], json=body).json()
            self.assertNotIn('other-private', p['payload_preview']); self.assertNotIn('my-form@example.invalid', p['payload_preview'])
            response = self.client.post('/api/v1/ai-tools/run', headers=self.headers[0], json={**body, 'consent_digest': p['consent_digest']})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([t['id'] for t in response.json()['templates']], [own.id])

    def test_rejected_upload_never_reaches_disk_parser_storage_or_ai(self):
        with TemporaryDirectory() as folder, patch.object(settings, 'UPLOAD_DIR', Path(folder)), patch('app.services.form_parser.analyze') as parser, patch('app.services.ai._client') as client:
            for name, data in [('fake.docx', b'%PDF-fake'), ('unsafe.docx', package([('../escape', b'bad')]))]:
                response = self.client.post('/api/v1/templates/upload', headers=self.headers[0], files={'file': (name, data)})
                self.assertEqual(response.status_code, 422, response.text)
            self.assertEqual(list(Path(folder).iterdir()), [])
            parser.assert_not_called(); client.assert_not_called()

    def test_recovery_history_and_ai_tools_reject_cross_account_and_cross_contract_ids(self):
        contract, doc = self.document()
        other, _ = self.document(self.users[1])
        row = ClauseReview(contract_id=contract.id, payload={'private': 'review body'})
        self.db.add_all([row, WorkspaceState(contract_id=contract.id, slot=f'document_{doc.id}', payload={'values': {'description': 'private'}})])
        self.db.commit()
        requests = [
            ('GET', f'/contracts/{contract.id}/workspace/document_{doc.id}', None),
            ('PUT', f'/contracts/{contract.id}/workspace/document_{doc.id}', {'payload': {}, 'revision': 0}),
            ('GET', f'/contracts/{other.id}/workspace/document_{doc.id}', None),
            ('GET', f'/contracts/{contract.id}/clause-review/history', None),
            ('GET', f'/contracts/{contract.id}/clause-review/history/{row.id}', None),
            ('GET', f'/contracts/{contract.id}/clause-review/history/{row.id}/pdf', None),
            ('GET', f'/contracts/{other.id}/clause-review/history/{row.id}/pdf', None),
            ('DELETE', f'/contracts/{contract.id}/clause-review/history/{row.id}', None),
            ('POST', f'/contracts/{other.id}/clause-review/history/{row.id}/compare', {'after_id': 999}),
            ('GET', f'/contracts/{contract.id}/ai-workflows/requirements/session', None),
            ('PUT', f'/contracts/{contract.id}/ai-workflows/requirements/session', {'payload': {'input': {}}, 'revision': 0}),
            ('POST', '/ai-tools/preview', {'operation': 'summary', 'target_id': doc.id}),
            ('POST', '/ai-tools/run', {'operation': 'review', 'target_id': contract.id, 'use_ai': True, 'consent_digest': 'a'*64}),
        ]
        with patch('app.services.ai._client') as client:
            for method, path, body in requests:
                response = self.client.request(method, '/api/v1'+path, headers=self.headers[1], json=body)
                self.assertEqual(response.status_code, 404, (path, response.text))
                self.assertNotIn('review body', response.text)
            client.assert_not_called()

    def test_expired_or_logged_out_sessions_cannot_read_recovery_preview_or_export(self):
        contract, doc = self.document()
        paths = [f'/documents/{doc.id}/preview', f'/documents/{doc.id}/preview-pages', f'/documents/{doc.id}/download', f'/contracts/{contract.id}/export', f'/contracts/{contract.id}/workspace/document_{doc.id}', f'/contracts/{contract.id}/clause-review/history']
        for revoked in ('expired', 'logout'):
            if revoked == 'expired':
                self.db.query(AuthSession).update({'expires_at': datetime.utcnow()-timedelta(seconds=1)}); self.db.commit()
            else:
                from tests.auth_helpers import auth_headers
                self.headers[0] = auth_headers(self.db, self.users[0].id)
                self.assertEqual(self.client.post('/api/v1/auth/logout', headers=self.headers[0]).status_code, 200)
            for path in paths:
                self.assertEqual(self.client.get('/api/v1'+path, headers=self.headers[0]).status_code, 401, path)

    def test_seal_grant_cannot_be_repurposed_for_another_document_or_zip(self):
        contract, doc = self.document()
        _, second = self.document()
        self.users[0].company.seal_image = 'data:image/png;base64,synthetic'
        self.db.commit()
        grant = approve(self.client, self.headers[0], f'document:{doc.id}:download')
        for path in [f'/documents/{second.id}/download', f'/contracts/{contract.id}/export']:
            self.assertEqual(self.client.get('/api/v1'+path, headers=grant).status_code, 403, path)

    def test_final_approval_is_invalid_after_content_or_seal_change_and_expiry(self):
        from app.models import SensitiveGrant
        from app.services import custom_plans
        from app.services.documents import custom_seal_version
        contract, doc = self.document()
        layout = custom_plans.local_layout('가상 계약서의 범위와 검수 조건', 'free', '가상 계약서')
        doc.template = Template(owner_id=self.users[0].id, kind='custom', name=layout.title, definition=custom_plans.definition(layout, '', 'user_reviewed'))
        self.users[0].company.seal_image = 'synthetic-seal'
        self.db.commit()
        version = custom_seal_version(doc, self.users[0].company)
        path = f'/api/v1/documents/{doc.id}/download?seal_version={version}'
        grant = approve(self.client, self.headers[0], f'document:{doc.id}:seal:{version}')
        original = dict(doc.values)
        with patch('app.routers.documents.download_content') as render:
            doc.values = {**original, 'custom_1': '승인 후 바뀐 본문'}; self.db.commit()
            self.assertEqual(self.client.get(path, headers=grant).status_code, 409)
            doc.values = original; self.users[0].company.seal_image = 'different-seal'; self.db.commit()
            self.assertEqual(self.client.get(path, headers=grant).status_code, 409)
            self.users[0].company.seal_image = 'synthetic-seal'; self.db.commit()
            self.db.query(SensitiveGrant).update({'expires_at': datetime.utcnow()-timedelta(seconds=1)}); self.db.commit()
            self.assertEqual(self.client.get(path, headers=grant).status_code, 403)
            render.assert_not_called()
