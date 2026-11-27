"""Offline regression tests. Any attempt to open a network connection fails."""
import asyncio
import io
import os
import socket
import tempfile
import time
import unittest
import zipfile
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

from fastapi import HTTPException

from app import config, database, download_service as downloads, main, query_service, search_cache
from app.models import DownloadRequest, MetadataFilters, MetadataSearchRequest, SearchRequest
from app.metadata_service import has_any_filter


def settings():
    return config.Settings(
        environments={name: config.DBEnvironment(name, name + '_user', 'fake',
                       name + '.invalid', 3306, True, name + '-bucket')
                      for name in ('production', 'staging')},
        common_db=config.CommonDB('common', 'fake', 'common.invalid', 3306, 'common'),
        max_search_rows=5000,
    )


def rows(count=1):
    return [dict(id=str(i), account_number='A', encounter_id=i, filePath=f'{i}.pdf',
                 facility_code='F', worktype='NOTE', document_id=i)
            for i in range(count)]


class ChunkBody(io.BytesIO):
    def read(self, size=-1):
        if not 0 < size <= downloads.CHUNK_SIZE:
            raise AssertionError('Unbounded read')
        return super().read(size)


class SafetyTests(unittest.TestCase):
    def setUp(self):
        self.network = patch.object(socket.socket, 'connect', side_effect=AssertionError('Network forbidden'))
        self.network.start()
        self.addCleanup(self.network.stop)
        self.cfg = settings()
        self.patches = [patch.object(module, 'get_settings', return_value=self.cfg)
                        for module in (main, downloads, database, query_service, search_cache)]
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)
        self.addCleanup(database.get_client_engine.cache_clear)
        self.addCleanup(database.get_engine.cache_clear)
        self.jobs = patch.dict(main._jobs, {}, clear=True)
        self.jobs.start()
        self.addCleanup(self.jobs.stop)
        search_cache.clear()
        self.addCleanup(search_cache.clear)

    def test_blank_filters_rejected_before_engine_lookup(self):
        for field in ('account_numbers', 'encounter_ids'):
            with self.subTest(field=field), patch.object(main, '_engine_for') as engine:
                request = SearchRequest(client='DEMO', selected_files=['filePath'], **{field: ['', '  ', '\t']})
                with self.assertRaises(HTTPException) as error:
                    main.search(request)
                self.assertEqual(error.exception.status_code, 400)
                engine.assert_not_called()

    def test_normalization_and_either_or(self):
        request = SearchRequest(client='DEMO', account_numbers=[' A ', '', 'A'], encounter_ids=[' '])
        main._require_one_direct_filter(request)
        self.assertEqual(request.account_numbers, ['A'])
        self.assertEqual(request.encounter_ids, [])
        request.encounter_ids = ['1']
        with self.assertRaises(HTTPException):
            main._require_one_direct_filter(request)
        self.assertFalse(has_any_filter(MetadataFilters(client_codes=[' '], encounter_ids=[''])))

    def test_query_layer_rejects_blank_without_connecting(self):
        engine = Mock()
        with self.assertRaises(ValueError):
            query_service.search_documents(engine, SearchRequest(client='DEMO', account_numbers=[' ']))
        engine.connect.assert_not_called()

    def test_environment_database_routing_without_connections(self):
        database.get_client_engine.cache_clear()
        database.get_engine.cache_clear()
        with patch.object(database, 'create_engine') as create:
            for environment in ('production', 'staging'):
                database.get_engine(environment)
                url = create.call_args.args[0]
                self.assertEqual(url.host, environment + '.invalid')
                self.assertEqual(url.username, environment + '_user')
                database.get_client_engine(environment, 'DEMO')
                url = create.call_args.args[0]
                self.assertEqual(url.host, environment + '.invalid')
                self.assertEqual(url.database, 'CAPC_APIGATEWAY_DEMO')

    def test_environment_config_prefixes_and_limits(self):
        values = {'COMMON_DB_USER': 'common', 'COMMON_DB_HOST': 'common.invalid',
                  'COMMON_DB_NAME': 'common', 'MAX_DOWNLOAD_BYTES': '1234'}
        for prefix in ('PROD', 'STAGING'):
            for suffix in ('DB_USER', 'DB_PASSWORD', 'DB_HOST', 'S3_BUCKET'):
                values[f'{prefix}_{suffix}'] = f'{prefix}_{suffix}_fake'
        with patch.dict(os.environ, values, clear=True):
            loaded = config.get_settings()
            self.assertEqual(loaded.environment('production').db_user, 'PROD_DB_USER_fake')
            self.assertEqual(loaded.environment('staging').s3_bucket, 'STAGING_S3_BUCKET_fake')
            self.assertEqual(loaded.max_download_bytes, 1234)
            os.environ['MAX_DOWNLOAD_JOBS'] = '0'
            with self.assertRaises(ValueError):
                config.get_settings()

    def test_metadata_uses_selected_webdb_environment(self):
        for environment in ('production', 'staging'):
            request = MetadataSearchRequest(environment=environment,
                filters=MetadataFilters(client_codes=['DEMO']), selected_files=['filePath'])
            with patch.object(main, 'get_common_engine'), \
                 patch.object(main, 'search_overall_data', return_value=[{'client_code': 'DEMO', 'encounter_id': 1}]), \
                 patch.object(main, 'list_client_codes', return_value=('DEMO',)) as clients, \
                 patch.object(main, 'get_client_engine') as engine, \
                 patch.object(main, 'search_documents', return_value=(rows(), False)) as search:
                main._resolve_via_common_db(request)
                clients.assert_called_once_with(environment)
                engine.assert_called_once_with(environment, 'DEMO')
                self.assertEqual(search.call_args.args[1].environment, environment)

    def all_parts(self, documents, **limits):
        client = Mock()
        client.get_object.side_effect = lambda **kwargs: {'Body': ChunkBody(b'abcd')}
        with patch.object(downloads, 'get_settings', return_value=replace(self.cfg, **limits)), \
             patch.object(downloads.boto3, 'client', return_value=client):
            parts = list(downloads.iter_zip_parts(documents, ['filePath']))
        names = []
        for result, _last in parts:
            self.addCleanup(result.cleanup)
            with zipfile.ZipFile(result.path) as archive:
                names.append(archive.namelist())
        return parts, names

    def test_byte_limit_splits_into_parts_without_losing_files(self):
        # Each fake file is 4 bytes, so 40 bytes holds 10 files per part.
        parts, names = self.all_parts(rows(25), max_download_bytes=40)
        self.assertEqual([len(item) for item in names], [10, 10, 5])
        self.assertEqual(len({name for item in names for name in item}), 25)
        self.assertEqual([last for _result, last in parts], [False, False, True])
        self.assertEqual(sum(result.file_count for result, _last in parts), 25)

    def test_file_count_alone_never_splits(self):
        _parts, names = self.all_parts(rows(30))
        self.assertEqual([len(item) for item in names], [30])

    def test_next_part_waits_until_previous_is_delivered(self):
        client = Mock()
        client.get_object.side_effect = lambda **kwargs: {'Body': ChunkBody(b'abcd')}
        request = DownloadRequest(search_id='s', selected_files=['filePath'])
        job = main._jobs['test'] = main.DownloadJob()

        async def send(_message): pass

        def wait_for(part):
            deadline = time.monotonic() + 5
            while not (job.part == part and job.archive is not None):
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.01)

        with patch.object(downloads, 'get_settings', return_value=replace(self.cfg, max_download_bytes=8)), \
             patch.object(downloads.boto3, 'client', return_value=client):
            thread = main.threading.Thread(
                target=main._run_download_job, args=('test', job, request, rows(5), 'production'), daemon=True)
            thread.start()
            for part, status in ((1, 'part_ready'), (2, 'part_ready'), (3, 'done')):
                wait_for(part)
                self.assertEqual(job.status, status)
                response = main.DownloadFileResponse('test', job)
                self.assertIn(f'_part{part}.zip', response.headers['content-disposition'])
                job.active_transfers += 1
                # The event loop needs a socket pair, which the network block forbids.
                call = response({'type': 'http', 'method': 'GET', 'headers': []}, None, send)
                self.network.stop()
                try:
                    asyncio.run(call)
                finally:
                    self.network.start()
            thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertNotIn('test', main._jobs)

    def test_abandoned_part_expires_and_stops_the_job(self):
        client = Mock()
        client.get_object.side_effect = lambda **kwargs: {'Body': ChunkBody(b'abcd')}
        request = DownloadRequest(search_id='s', selected_files=['filePath'])
        job = main._jobs['test'] = main.DownloadJob()
        with patch.object(downloads, 'get_settings', return_value=replace(self.cfg, max_download_bytes=4)), \
             patch.object(downloads.boto3, 'client', return_value=client):
            thread = main.threading.Thread(
                target=main._run_download_job, args=('test', job, request, rows(3), 'production'), daemon=True)
            thread.start()
            deadline = time.monotonic() + 5
            while job.status != 'part_ready':
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.01)
            archive = job.archive
            job.expires_at = 0
            main._cleanup_expired_jobs()
            thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertNotIn('test', main._jobs)
        self.assertFalse(archive.path.exists())

    def test_both_buckets_stream_to_disk_and_close_bodies(self):
        for environment in ('production', 'staging'):
            bodies = []
            client = Mock()
            def get_object(**kwargs):
                self.assertEqual(kwargs['Bucket'], environment + '-bucket')
                body = ChunkBody(b'content' * 200000)
                bodies.append(body)
                return {'Body': body}
            client.get_object.side_effect = get_object
            progress = []
            with patch.object(downloads.boto3, 'client', return_value=client):
                (result, _last), = list(downloads.iter_zip_parts(
                    rows(10), ['filePath'], environment=environment, progress_callback=progress.append))
            try:
                self.assertIsInstance(result.path, Path)
                self.assertEqual(result.file_count, 10)
                with zipfile.ZipFile(result.path) as archive:
                    self.assertEqual(len(archive.namelist()), 10)
                    self.assertEqual(archive.read('files/A_0_F_NOTE_0.txt'), b'content' * 200000)
                self.assertTrue(all(body.closed for body in bodies))
                self.assertEqual(progress[-1].files_done, 10)
                client.close.assert_called_once()
            finally:
                result.cleanup()
            self.assertFalse(result.path.exists())

    def test_all_files_folder_preserves_100_encounters_and_name_collisions(self):
        request = DownloadRequest(search_id='s', selected_files=['filePath'])
        documents = [dict(id=str(i), account_number='A', encounter_id=i,
                          filePath='shared/document.txt', facility_code='F',
                          worktype='NOTE', document_id=i) for i in range(100)]
        # Repeated document rows within an encounter still download only once.
        documents.append(dict(documents[0]))
        client = Mock()
        client.get_object.side_effect = lambda **kwargs: {'Body': ChunkBody(b'original')}
        self.assertEqual(downloads.download_totals(documents, request.selected_files,
                                                  request.folder_structure), (100, 100))
        with patch.object(downloads.boto3, 'client', return_value=client):
            (result, _last), = list(downloads.iter_zip_parts(
                documents, request.selected_files, request.folder_structure))
        try:
            self.assertEqual(result.file_count, 100)
            with zipfile.ZipFile(result.path) as archive:
                names = archive.namelist()
                self.assertEqual(len(set(names)), 100)
                self.assertEqual({str(Path(name).parent) for name in names}, {'files'})
                self.assertIn('files/A_0_F_NOTE_0.txt', names)
                self.assertIn('files/A_99_F_NOTE_99.txt', names)
                self.assertTrue(all(archive.read(name) == b'original' for name in names))
        finally:
            result.cleanup()

    def test_original_names_for_multiple_documents_and_other_file_types(self):
        documents = [dict(account_number='ACC', encounter_id=42, facility_code='FAC',
                          worktype='NOTE', document_id=i, filePath=f'doc/{i}.xml',
                          orignal_path=f'pdf/{i}.pdf') for i in (10, 11)]
        for structure in ('single_folder', 'facility_wise'):
            items = downloads.collect_download_items(
                documents, ['filePath', 'orignal_path'], 'bucket', structure)
            self.assertEqual([item.filename for item in items],
                             ['ACC_42_FAC_NOTE_10.txt', '10.pdf',
                              'ACC_42_FAC_NOTE_11.txt', '11.pdf'])
            self.assertEqual(items[0].key, 'ezcapc/doc/10.xml')

    def test_oversized_file_is_skipped_and_leaves_no_temporary_files(self):
        body = ChunkBody(b'too large')
        client = Mock()
        client.get_object.return_value = {'Body': body}
        with tempfile.TemporaryDirectory() as parent:
            factory = tempfile.TemporaryDirectory
            with patch.object(downloads, 'get_settings', return_value=replace(self.cfg, max_download_bytes=2)), \
                 patch.object(downloads.boto3, 'client', return_value=client), \
                 patch.object(downloads.tempfile, 'TemporaryDirectory',
                              side_effect=lambda **kw: factory(dir=parent, **kw)):
                (result, is_last), = list(downloads.iter_zip_parts(rows(), ['filePath']))
                self.assertEqual((result.file_count, result.skipped_count, is_last), (0, 1, True))
                result.cleanup()
            self.assertEqual(list(Path(parent).iterdir()), [])
        self.assertTrue(body.closed)

    def test_failed_files_reported(self):
        client = Mock()
        client.get_object.side_effect = RuntimeError('missing')
        with patch.object(downloads.boto3, 'client', return_value=client):
            (result, _last), = list(downloads.iter_zip_parts(rows(2), ['filePath']))
        try:
            self.assertEqual((result.file_count, result.skipped_count), (0, 2))
            with zipfile.ZipFile(result.path) as archive:
                self.assertTrue(all('FAILED_' in name for name in archive.namelist()))
        finally:
            result.cleanup()

    def make_job(self):
        directory = tempfile.TemporaryDirectory()
        path = Path(directory.name) / 'test.zip'
        path.write_bytes(b'test archive')
        archive = downloads.ZipResult(path, directory, 1, 0)
        self.addCleanup(archive.cleanup)
        job = main.DownloadJob(status='done', archive=archive, expires_at=time.monotonic() + 100)
        main._jobs['test'] = job
        return job

    def test_file_response_streams_and_cleans_after_delivery(self):
        job = self.make_job()
        response = main.download_file('test')
        self.assertTrue(job.archive.path.exists())
        sent = []
        async def send(message): sent.append(message)
        asyncio.run(response({'type': 'http', 'method': 'GET', 'headers': []}, None, send))
        self.assertEqual(b''.join(m.get('body', b'') for m in sent), b'test archive')
        self.assertNotIn('test', main._jobs)
        self.assertFalse(job.archive.path.exists())

    def test_failed_transfer_remains_retryable_and_expires(self):
        job = self.make_job()
        response = main.download_file('test')
        async def send(_message): raise OSError('disconnected')
        with self.assertRaises(OSError):
            asyncio.run(response({'type': 'http', 'method': 'GET', 'headers': []}, None, send))
        self.assertEqual(job.active_transfers, 0)
        self.assertIn('test', main._jobs)
        job.expires_at = 0
        main._cleanup_expired_jobs()
        self.assertNotIn('test', main._jobs)
        self.assertFalse(job.archive.path.exists())

    def test_active_transfers_protected_from_expiry(self):
        job = self.make_job()
        job.expires_at = 0
        job.active_transfers = 1
        main._cleanup_expired_jobs()
        self.assertIn('test', main._jobs)
        self.assertTrue(job.archive.path.exists())

    def test_partial_download_does_not_delete_archive(self):
        job = self.make_job()
        response = main.download_file('test')
        sent = []
        async def send(message): sent.append(message)
        asyncio.run(response({'type': 'http', 'method': 'GET',
                              'headers': [(b'range', b'bytes=0-3')]}, None, send))
        self.assertEqual(sent[0]['status'], 206)
        self.assertTrue(job.archive.path.exists())
        self.assertEqual(job.active_transfers, 0)

    def test_completed_job_owns_disk_archive_and_expires(self):
        job = self.make_job()
        archive = job.archive
        job.archive = None
        job.status = 'running'
        request = DownloadRequest(search_id='s', selected_files=['filePath'])
        with patch.object(main, 'iter_zip_parts', return_value=(item for item in [(archive, True)])):
            main._run_download_job('test', job, request, rows(), 'production')
        self.assertEqual(job.status, 'done')
        self.assertIs(job.archive, archive)
        self.assertGreater(job.expires_at, time.monotonic())
        job.expires_at = 0
        main._cleanup_expired_jobs()
        self.assertFalse(archive.path.exists())

    def test_capacity_rejects_before_starting_thread(self):
        main._jobs.update({str(i): main.DownloadJob() for i in range(self.cfg.max_download_jobs)})
        request = DownloadRequest(search_id='s', selected_files=['filePath'])
        with patch.object(main.threading, 'Thread') as thread:
            with self.assertRaises(HTTPException) as error:
                main._start_download_job(request, rows(), 'production')
            self.assertEqual(error.exception.status_code, 429)
            thread.assert_not_called()

    # --- saved searches -------------------------------------------------

    def test_saved_searches_drop_oldest_expire_and_replace(self):
        cfg = replace(self.cfg, max_stored_searches=2, search_cache_ttl_seconds=600)
        with patch.object(search_cache, 'get_settings', return_value=cfg):
            first = search_cache.store_search('production', rows())
            second = search_cache.store_search('production', rows())
            third = search_cache.store_search('staging', rows())
            self.assertIsNone(search_cache.get_search(first))  # oldest pushed out early
            self.assertEqual(search_cache.get_search(third).environment, 'staging')
            fourth = search_cache.store_search('production', rows(), replaces=third)
            self.assertIsNone(search_cache.get_search(third))  # same tab's old search
            self.assertIsNotNone(search_cache.get_search(second))
            later = time.monotonic() + 601
            with patch.object(search_cache.time, 'monotonic', return_value=later):
                self.assertIsNone(search_cache.get_search(fourth))  # older than the TTL

    def test_download_uses_saved_rows_without_querying(self):
        with patch.object(main, 'search_documents') as query, \
             patch.object(main, '_engine_for') as engine:
            search_id = search_cache.store_search('staging', rows(3))
            request = DownloadRequest(search_id=search_id, result_ids=['0', '2'],
                                      selected_files=['filePath'])
            with patch.object(main, '_start_download_job', return_value={}) as start:
                main.download_start(request)
            query.assert_not_called()
            engine.assert_not_called()
        _request, chosen, environment = start.call_args.args
        self.assertEqual([row['id'] for row in chosen], ['0', '2'])
        self.assertEqual(environment, 'staging')

    def test_expired_search_asks_to_search_again(self):
        request = DownloadRequest(search_id='gone', selected_files=['filePath'])
        with self.assertRaises(HTTPException) as error:
            main.download_start(request)
        self.assertEqual(error.exception.status_code, 410)
        self.assertEqual(error.exception.detail, main.SEARCH_EXPIRED)

    def test_search_saves_rows_and_replaces_previous(self):
        request = SearchRequest(client='DEMO', account_numbers=['A'], selected_files=['filePath'])
        with patch.object(main, '_engine_for'), \
             patch.object(main, 'search_documents', return_value=(rows(2), True)):
            first = main.search(request)
            request.replaces_search_id = first['search_id']
            second = main.search(request)
        self.assertTrue(second['truncated'])
        self.assertEqual(second['limit'], self.cfg.max_search_rows)
        self.assertIsNone(search_cache.get_search(first['search_id']))
        self.assertEqual(len(search_cache.get_search(second['search_id']).rows), 2)

    # --- search row limit -----------------------------------------------

    def fake_engine(self, count):
        engine = MagicMock()
        connection = engine.connect.return_value.__enter__.return_value
        connection.execute.side_effect = lambda _statement, params: Mock(
            mappings=lambda: [dict(account_number='A', encounter_id=i)
                              for i in range(min(count, params['limit']))])
        return engine

    def test_row_limit_reports_truncation(self):
        request = SearchRequest(client='DEMO', account_numbers=['A'], selected_files=['filePath'])
        for count, truncated in ((10, False), (11, True)):
            with self.subTest(count=count):
                found, cut = query_service.search_documents(self.fake_engine(count), request, limit=10)
                self.assertEqual((len(found), cut), (10, truncated))

    def test_row_limit_is_a_total_across_metadata_clients(self):
        cfg = replace(self.cfg, max_search_rows=5)
        request = MetadataSearchRequest(filters=MetadataFilters(client_codes=['X', 'Y', 'Z']),
                                        selected_files=['filePath'])
        limits = []

        def search(_engine, _request, limit):
            limits.append(limit)
            return rows(min(3, limit)), limit < 3

        metadata = [{'client_code': code, 'encounter_id': 1} for code in ('X', 'Y', 'Z')]
        with patch.object(main, 'get_settings', return_value=cfg), \
             patch.object(main, 'get_common_engine'), patch.object(main, 'get_client_engine'), \
             patch.object(main, 'search_overall_data', return_value=metadata), \
             patch.object(main, 'list_client_codes', return_value=('X', 'Y', 'Z')), \
             patch.object(main, 'search_documents', side_effect=search):
            found, summary = main._resolve_via_common_db(request)
        self.assertEqual(limits, [5, 2])  # the third client is never queried
        self.assertEqual(len(found), 5)
        self.assertTrue(summary['rows_truncated'])

    # --- stop -----------------------------------------------------------

    def test_stop_finishes_current_batch_and_lists_the_rest(self):
        client = Mock()
        client.get_object.side_effect = lambda **kwargs: {'Body': ChunkBody(b'abcd')}
        answers = iter([False, True])
        with patch.object(downloads.boto3, 'client', return_value=client):
            (result, is_last), = list(downloads.iter_zip_parts(
                rows(20), ['filePath'], should_stop=lambda: next(answers)))
        self.addCleanup(result.cleanup)
        batch = self.cfg.download_concurrency
        self.assertTrue(is_last)
        self.assertEqual(result.file_count, batch)
        self.assertEqual(client.get_object.call_count, batch)
        with zipfile.ZipFile(result.path) as archive:
            listed = archive.read(downloads.NOT_DOWNLOADED_NAME).decode().splitlines()
        self.assertEqual(len([line for line in listed if '\t' in line]), 20 - batch)

    def test_stop_with_nothing_downloaded_frees_the_job(self):
        client = Mock()
        request = DownloadRequest(search_id='s', selected_files=['filePath'])
        job = main._jobs['test'] = main.DownloadJob(stop_requested=True)
        with patch.object(downloads.boto3, 'client', return_value=client):
            main._run_download_job('test', job, request, rows(3), 'production')
        client.get_object.assert_not_called()
        self.assertEqual(job.status, 'stopped')
        self.assertIsNone(job.archive)
        self.assertEqual(main.download_progress('test')['status'], 'stopped')
        self.assertNotIn('test', main._jobs)

    def test_stop_endpoint_marks_running_jobs_only(self):
        main._jobs['run'] = main.DownloadJob()
        main._jobs['done'] = main.DownloadJob(status='done')
        self.assertTrue(main.download_stop('run')['stop_requested'])
        self.assertFalse(main.download_stop('done')['stop_requested'])
        with self.assertRaises(HTTPException):
            main.download_stop('missing')


if __name__ == '__main__':
    unittest.main()
