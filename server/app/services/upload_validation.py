"""Shared bounded container validation, before saving or invoking document parsers."""
import re
import stat
import zlib
from io import BytesIO
from pathlib import PurePosixPath
from urllib.parse import urlsplit
from zipfile import BadZipFile, ZipFile

from fastapi import HTTPException
from lxml import etree

MAX_EXPANDED = 20 * 1024 * 1024
MAX_ENTRIES = 3000
MAX_XML = 2 * 1024 * 1024
MAX_PAGES = 20
MAX_XML_NODES = 100000


def reject(message='지원 형식과 파일의 실제 내용이 다르거나 안전하게 읽을 수 없는 문서입니다.', status=422):
    raise HTTPException(status, message)


def validate_archive(data, extension):
    with ZipFile(BytesIO(data)) as archive:
        entries = archive.infolist()
        if len(entries) > MAX_ENTRIES or sum(e.file_size for e in entries) > MAX_EXPANDED:
            reject('문서의 압축 해제 크기 또는 내부 항목 수가 제한을 초과했습니다.', 413)
        names = set()
        nodes = 0
        for entry in entries:
            # ZipInfo normalizes backslashes on Windows and truncates NULs.
            # Check the original header name before using its normalized view.
            name = entry.orig_filename
            path = PurePosixPath(name)
            normalized = name.casefold().rstrip('/')
            if (normalized in names or not normalized or path.is_absolute() or '..' in path.parts
                    or '\\' in name or ':' in name or '\x00' in name or entry.flag_bits & 1
                    or stat.S_ISLNK(entry.external_attr >> 16)):
                reject('암호화·중복·잘못된 내부 경로가 있는 문서입니다.')
            names.add(normalized)
            lower = name.lower()
            if (any(part.lower() in ('embeddings', 'scripts') for part in path.parts)
                    or any(s in lower for s in ('vbaproject', 'vba_data', 'oleobject'))
                    or path.suffix.lower() in ('.exe', '.dll', '.js', '.vbs', '.ps1', '.bat', '.cmd', '.bin', '.ole', '.ocx', '.hta', '.lnk')):
                reject('매크로·스크립트·실행 파일·첨부 개체가 포함된 문서는 업로드할 수 없습니다.')
            is_xml = lower.endswith(('.xml', '.rels', '.hpf'))
            if is_xml and entry.file_size > MAX_XML:
                reject('문서 내부 XML이 너무 큽니다.', 413)
            if entry.file_size > 1024 * 1024 and entry.file_size > max(1, entry.compress_size) * 1000:
                reject('문서 압축률이 허용 범위를 초과했습니다.', 413)
            # Reading every member verifies CRC and ensures hidden members obey the same policy.
            with archive.open(entry) as member:
                content = member.read(min(entry.file_size, MAX_EXPANDED) + 1)
            if len(content) != entry.file_size:
                reject()
            if content.startswith((bytes.fromhex('D0CF11E0A1B11AE1'), b'MZ')):
                reject('실행 파일 또는 OLE 첨부 개체가 포함된 문서입니다.')
            if is_xml:
                root = etree.fromstring(content, etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False))
                if root.getroottree().docinfo.doctype:
                    reject('외부 엔터티 또는 DTD가 있는 문서는 업로드할 수 없습니다.')
                for node in root.iter():
                    nodes += 1
                    if nodes > MAX_XML_NODES:
                        reject('문서 내부 구조가 너무 복잡합니다.', 413)
                    if not isinstance(node.tag, str):
                        continue
                    local = etree.QName(node).localname
                    if extension == 'hwpx':
                        for key, value in node.attrib.items():
                            if etree.QName(key).localname in ('href', 'src') and (urlsplit(value).scheme or value.startswith(('//', '\\\\'))):
                                reject('외부 자료 참조가 있는 HWPX 문서입니다.')
                    if local in ('gridSpan', 'gridBefore', 'gridAfter'):
                        raw = node.get('{http://schemas.openxmlformats.org/wordprocessingml/2006/main}val', '1')
                        if not raw.isdecimal() or not 0 <= int(raw) <= 100:
                            reject('문서 표의 열 범위가 너무 큽니다.', 413)
                    if local == 'tbl':
                        # Small XML can request enormous logical grids in Office parsers.
                        rows = [n for n in node.iter() if isinstance(n.tag, str) and etree.QName(n).localname == 'tr']
                        cells = [n for n in node.iter() if isinstance(n.tag, str) and etree.QName(n).localname == 'tc']
                        if len(rows) > 1000 or len(cells) > 10000:
                            reject('문서 표의 행 또는 셀 수가 너무 많습니다.', 413)
                        expanded = 0
                        for cell in cells:
                            spans = cell.findall('.//{http://schemas.openxmlformats.org/wordprocessingml/2006/main}gridSpan')
                            expanded += max(1, sum(int(n.get('{http://schemas.openxmlformats.org/wordprocessingml/2006/main}val', '1')) for n in spans))
                        if expanded > 20000:
                            reject('문서 표의 병합 셀 범위가 너무 큽니다.', 413)
                        for key, limit in (('rowCnt', 1000), ('colCnt', 100)):
                            if node.get(key) and (not node.get(key).isdecimal() or int(node.get(key)) > limit):
                                reject('문서 표 크기가 너무 큽니다.', 413)
                    if local == 'tblGrid' and len(node) > 100:
                        reject('문서 표의 열 수가 너무 많습니다.', 413)
                    if local == 'Relationship':
                        target, kind = node.get('Target', ''), node.get('Type', '')
                        if kind.lower().endswith(('/oleobject', '/package', '/attachedtemplate')):
                            reject('첨부 개체 또는 외부 서식 참조가 있는 문서입니다.')
                        if node.get('TargetMode', '').lower() == 'external':
                            # Ordinary web hyperlinks are inert; linked images/templates and local files are not.
                            if not (kind.endswith('/hyperlink') and urlsplit(target).scheme.lower() in ('https', 'http', 'mailto')):
                                reject('외부 자료를 불러오는 참조가 있는 문서는 업로드할 수 없습니다.')
                    if extension == 'docx' and local in ('Override', 'Default'):
                        if any(s in node.get('ContentType', '').lower() for s in ('macroenabled', 'vbaproject', 'oleobject')):
                            reject('매크로 또는 첨부 개체가 있는 문서입니다.')
        if extension == 'docx' and not {'word/document.xml', '[content_types].xml'} <= names:
            reject('DOCX 본문을 찾을 수 없습니다.')
        if extension == 'hwpx' and not any(re.fullmatch(r'contents/section\d+\.xml', n) for n in names):
            reject('HWPX 본문을 찾을 수 없습니다.')


def validate_pdf(data):
    import pymupdf
    if not data.startswith(b'%PDF-'):
        reject('PDF 파일 형식이 아닙니다.')
    with pymupdf.open(stream=data, filetype='pdf') as pdf:
        if pdf.needs_pass or not 1 <= pdf.page_count <= MAX_PAGES:
            reject('암호 없는 1~20페이지 PDF를 사용하세요.')
        if pdf.xref_length() > 20000:
            reject('PDF 내부 개체가 너무 많습니다.', 413)
        if pdf.embfile_count():
            reject('첨부 파일이 있는 PDF는 업로드할 수 없습니다.')
        for xref in range(1, pdf.xref_length()):
            keys = pdf.xref_get_keys(xref)
            action = pdf.xref_get_key(xref, 'S')[1] if 'S' in keys else ''
            if any(k in keys for k in ('JS', 'JavaScript', 'RichMediaContent', 'XFA')) or action in ('/JavaScript', '/Launch', '/SubmitForm', '/ImportData', '/GoToR'):
                reject('스크립트 또는 외부 실행 동작이 있는 PDF입니다.')
            if action == '/URI' and urlsplit(pdf.xref_get_key(xref, 'URI')[1]).scheme.lower() not in ('https', 'http', 'mailto'):
                reject('안전하지 않은 외부 파일 참조가 있는 PDF입니다.')


def validate_hwp(data):
    import olefile
    if not data.startswith(bytes.fromhex('D0CF11E0A1B11AE1')):
        reject('HWP 파일 형식이 아닙니다.')
    with olefile.OleFileIO(BytesIO(data), raise_defects=olefile.DEFECT_INCORRECT) as ole:
        paths = ole.listdir()
        if len(paths) > MAX_ENTRIES or sum(ole.get_size(p) for p in paths) > MAX_EXPANDED:
            reject('HWP 내부 크기 또는 항목 수가 너무 큽니다.', 413)
        if not ole.exists('FileHeader') or ole.get_size('FileHeader') > 1024:
            reject('HWP 파일 형식이 아닙니다.')
        header = ole.openstream('FileHeader').read()
        if len(header) < 40 or header[:32].rstrip(b'\0') != b'HWP Document File' or header[35] != 5:
            reject('HWP 5.x 파일을 사용하세요.')
        flags = int.from_bytes(header[36:40], 'little')
        if flags & ((1 << 1) | (1 << 2) | (1 << 4) | (1 << 8) | (1 << 10)):
            reject('암호화·DRM 제한 HWP는 업로드할 수 없습니다.')
        if any(any(part.lower() in ('scripts', 'vba', 'objectpool') or part.lower().endswith(('.ole', '.exe', '.dll', '.js')) for part in path) for path in paths):
            reject('스크립트 또는 첨부 개체가 있는 HWP입니다.')
        expanded = 0
        for path in paths:
            if path[0] not in ('BodyText', 'DocInfo'):
                continue
            raw = ole.openstream(path).read()
            if flags & 1:
                decoder = zlib.decompressobj(-15)
                raw = decoder.decompress(raw, MAX_EXPANDED - expanded + 1)
                if decoder.unconsumed_tail or not decoder.eof:
                    reject('HWP 압축 본문의 크기가 너무 크거나 손상되었습니다.', 413)
            expanded += len(raw)
            if expanded > MAX_EXPANDED:
                reject('HWP 압축 해제 크기가 너무 큽니다.', 413)


def validate_upload(data: bytes, extension: str, *, max_file: int):
    extension = extension.lower().lstrip('.')
    if not data:
        reject('빈 파일은 업로드할 수 없습니다.')
    if len(data) > max_file:
        reject('파일 업로드 용량 제한을 초과했습니다.', 413)
    try:
        if extension in ('docx', 'hwpx'):
            if not data.startswith(b'PK\x03\x04'):
                reject('문서의 실제 파일 형식을 확인하세요.')
            validate_archive(data, extension)
        elif extension == 'pdf':
            validate_pdf(data)
        elif extension == 'hwp':
            validate_hwp(data)
        elif extension == 'txt':
            if '\x00' in data.decode('utf-8-sig'):
                reject('UTF-8 텍스트 파일을 사용하세요.')
        else:
            reject('지원하지 않는 파일 형식입니다.')
    except HTTPException:
        raise
    except (BadZipFile, ValueError, UnicodeError, OSError, RuntimeError, etree.XMLSyntaxError, KeyError, zlib.error):
        reject('문서가 손상되었거나 암호화되어 안전하게 읽을 수 없습니다.')
