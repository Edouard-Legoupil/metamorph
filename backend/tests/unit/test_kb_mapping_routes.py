"""Route registration guards for the mapping surface.

Two failures are cheap to make and expensive to notice: a route that is defined
twice (the last one wins silently), and ``/mapping-runs/diff`` being captured by
``/mapping-runs/{run_id}`` because it was declared first. The second produced the
doubled-prefix 404s this codebase already fixed once; here the same class of
mistake would turn a diff request into a 404 for a run named "diff".
"""


def _paths():
    from app.api.v1.endpoints.kb import router

    return [route.path for route in router.routes]


def test_the_framework_and_mapping_routes_are_registered():
    paths = set(_paths())
    expected = {
        "/kb/instances/{instance_id}/frameworks",
        "/kb/instances/{instance_id}/frameworks/import",
        "/kb/instances/{instance_id}/frameworks/{framework_id}/components",
        "/kb/instances/{instance_id}/frameworks/{framework_id}/publish",
        "/kb/instances/{instance_id}/mapping-runs",
        "/kb/instances/{instance_id}/mapping-runs/diff",
        "/kb/instances/{instance_id}/mapping-runs/{run_id}",
        "/kb/instances/{instance_id}/mapping-runs/{run_id}/execute",
        "/kb/instances/{instance_id}/documents/{document_id}/mappings",
        "/kb/instances/{instance_id}/framework-components/{component_id}/documents",
        "/kb/instances/{instance_id}/documents/{document_id}/chunks",
        "/kb/instances/{instance_id}/documents/{document_id}/chunks/{chunk_id}/section",
    }
    assert expected <= paths


def test_diff_is_declared_before_the_run_id_route():
    paths = _paths()
    assert paths.index(
        "/kb/instances/{instance_id}/mapping-runs/diff"
    ) < paths.index("/kb/instances/{instance_id}/mapping-runs/{run_id}")
