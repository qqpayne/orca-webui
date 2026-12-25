from orca_server.main import create_app


def test_openapi_covers_json_and_binary_contracts():
    paths = create_app().openapi()['paths']
    for path, methods in paths.items():
        for method, operation in methods.items():
            if method not in ('get', 'post', 'put', 'patch', 'delete'):
                continue
            responses = operation['responses']
            assert responses['409']['content']['application/json']['schema']['$ref'].endswith('/ErrorBody')
            if '/health/' in path or response_is_empty(responses):
                continue
            response = responses.get('200') or responses.get('201')
            content = response['content']
            if path.endswith('/chunks'):
                assert 'application/octet-stream' in operation['requestBody']['content']
                assert {p['name'] for p in operation['parameters']} >= {'Upload-Offset', 'Content-Length', 'X-Chunk-SHA256'}
            if path.endswith('{entry_id}') and method == 'get':
                assert 'application/octet-stream' in content
            elif 'application/json' in content:
                schema = content['application/json']['schema']
                assert schema, (method, path)


def response_is_empty(responses):
    return '204' in responses


def test_project_contents_routes_precede_uuid_and_document_payloads():
    paths = create_app().openapi()["paths"]
    prefix = "/api/v1/projects/"
    assert list(paths).index(prefix + "contents") < list(paths).index(prefix + "{project_id}")
    assert list(paths).index(prefix + "file") < list(paths).index(prefix + "{project_id}")
    contents = paths[prefix + "contents"]["get"]["responses"]["200"]["content"]["application/json"]
    assert contents["schema"]["$ref"].endswith("/ProjectContents")
    assert "application/octet-stream" in paths[prefix + "file"]["get"]["responses"]["200"]["content"]
