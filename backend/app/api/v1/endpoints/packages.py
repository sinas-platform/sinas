"""Packages API endpoints — installable integration packages."""
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import PlainTextResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_current_user_with_permissions, set_permission_used
from app.core.database import get_db
from app.core.permissions import check_permission
from app.schemas.package import (
    PackageCreateRequest,
    PackageDetachRequest,
    PackageDetachResponse,
    PackageInstallRequest,
    PackageInstallResponse,
    PackageListResponse,
    PackagePreviewRequest,
    PackageResponse,
)
from app.services.package_service import PackageInUse, PackageService
from app.schemas.package_repository import CatalogEntry


async def _source(db: AsyncSession, body) -> tuple[str, Optional[str], Optional[str]]:
    """The YAML to install: given, or fetched from a package repository and
    checked against its index. Returns (yaml, repository name, file URL)."""
    if body.source is not None:
        return body.source, None, None
    from sqlalchemy import select

    from app.models.package_repository import PackageRepository
    from app.services import package_repositories as repos

    repository = (
        await db.execute(select(PackageRepository).where(PackageRepository.name == body.repository))
    ).scalar_one_or_none()
    if repository is None:
        raise HTTPException(status_code=404, detail=f"Package repository '{body.repository}' not found")
    try:
        yaml_content, _entry, url = await repos.fetch_package(db, repository, body.package)
    except repos.RepositoryError as e:
        await db.commit()  # keep a refresh it did (or its error) on the row
        raise HTTPException(status_code=502, detail=str(e)) from e
    await db.commit()
    return yaml_content, repository.name, url


async def _with_status(db: AsyncSession, packages: list, model):
    """Packages as `model`, with the repository each follows and whether an
    update is published there."""
    from app.services import package_dependencies as deps
    from app.services import package_repositories as repos

    status_by_id = await repos.package_status(db, packages)
    installed = list((await deps.installed_packages(db)).values())
    dependencies_by_id = deps.dependency_status(packages, installed)
    out = []
    for package in packages:
        item = model.model_validate(package).model_dump()
        status = dict(status_by_id.get(package.id, {}))
        item["source_repository"] = status.pop("repository", None) or package.source_repository
        item.update(status)
        item.update(dependencies_by_id.get(package.id, {}))
        out.append(model(**item))
    return out

router = APIRouter(prefix="/packages", tags=["packages"])


@router.post("/install", response_model=PackageInstallResponse)
async def install_package(
    request: Request,
    body: PackageInstallRequest,
    db: AsyncSession = Depends(get_db),
    current_user_data: tuple = Depends(get_current_user_with_permissions),
):
    """Install a package from YAML content, or upgrade it in place.

    The org's overlays on the package's resources are checked against the
    new version (the three-way check: the installed version, the new one,
    the overlay) and listed under `overlays` with their status. A broken
    overlay refuses the install (400, naming it) unless
    suspendBrokenOverlays is set: it is then suspended (kept, listed, not
    applied until written again). Conflicts and redundant operations are
    warnings; the overlay keeps applying."""
    user_id, permissions = current_user_data

    if not check_permission(permissions, "sinas.packages.install:all"):
        set_permission_used(request, "sinas.packages.install:all", has_perm=False)
        raise HTTPException(status_code=403, detail="Not authorized to install packages")
    set_permission_used(request, "sinas.packages.install:all", has_perm=True)

    source, repository, file_url = await _source(db, body)
    service = PackageService(db)
    try:
        package, apply_result = await service.install(
            source,
            user_id,
            variables=body.variables,
            allow_broad_role_permissions=body.allowBroadRolePermissions,
            instance=body.instance,
            source=(repository, file_url) if repository is not None else None,
            adopt_unmanaged=body.adoptUnmanaged,
            dependency_variables=body.dependencyVariables,
            allow_breaking_dependents=body.allowBreakingDependents,
            suspend_broken_overlays=body.suspendBrokenOverlays,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    checks = service.overlay_checks
    installed_dependencies = service.installed_dependencies
    shown = await _with_status(db, [package] + [p for p, _ in installed_dependencies], PackageResponse)
    return PackageInstallResponse(
        package=shown[0].model_dump(mode="json"),
        apply=apply_result.model_dump(mode="json"),
        dependencies=[
            {
                "package": shown_dep.model_dump(mode="json"),
                "apply": dep_result.model_dump(mode="json"),
                "overlays": [c.as_dict() for c in checks.get(dep.name, [])],
            }
            for shown_dep, (dep, dep_result) in zip(shown[1:], installed_dependencies)
        ],
        overlays=[c.as_dict() for c in checks.get(package.name, [])],
    )


@router.post("/preview")
async def preview_package(
    request: Request,
    body: PackagePreviewRequest,
    db: AsyncSession = Depends(get_db),
    current_user_data: tuple = Depends(get_current_user_with_permissions),
):
    """Preview a package install (dry run). Returns variable declarations if the package requires input.

    `overlays` lists the org's overlays on the package's resources, each
    with its status against the new version: applied, redundant, conflict
    (the package changed a field the overlay sets; the org's value keeps
    winning), broken (an error, or with suspendBrokenOverlays a warning and
    action "suspend"), dormant or suspended."""
    user_id, permissions = current_user_data

    if not check_permission(permissions, "sinas.packages.install:all"):
        set_permission_used(request, "sinas.packages.install:all", has_perm=False)
        raise HTTPException(status_code=403, detail="Not authorized to preview packages")
    set_permission_used(request, "sinas.packages.install:all", has_perm=True)

    source, repository, _url = await _source(db, body)
    service = PackageService(db)
    try:
        result, variable_declarations, requires_input, install_info = await service.preview(
            source, user_id, variables=body.variables, instance=body.instance,
            adopt_unmanaged=body.adoptUnmanaged,
            dependency_variables=body.dependencyVariables,
            allow_breaking_dependents=body.allowBreakingDependents,
            repository=repository,
            suspend_broken_overlays=body.suspendBrokenOverlays,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    response = result.model_dump(mode="json")
    response["variables"] = variable_declarations
    response["requires_input"] = requires_input
    response.update(install_info)   # instance, package_name, multi_instance
    return response


@router.post("/create")
async def create_package(
    request: Request,
    body: PackageCreateRequest,
    db: AsyncSession = Depends(get_db),
    current_user_data: tuple = Depends(get_current_user_with_permissions),
):
    """Create a package YAML from selected resources."""
    user_id, permissions = current_user_data

    if not check_permission(permissions, "sinas.packages.create:all"):
        set_permission_used(request, "sinas.packages.create:all", has_perm=False)
        raise HTTPException(status_code=403, detail="Not authorized to create packages")
    set_permission_used(request, "sinas.packages.create:all", has_perm=True)

    service = PackageService(db)
    resources = [r.model_dump() for r in body.resources]
    yaml_content = await service.create_from_resources(
        name=body.name,
        version=body.version,
        resources=resources,
        description=body.description,
        author=body.author,
        url=body.url,
    )

    return {"yaml": yaml_content}


@router.get("", response_model=list[PackageListResponse])
async def list_packages(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user_data: tuple = Depends(get_current_user_with_permissions),
):
    """List all installed packages."""
    user_id, permissions = current_user_data

    if not check_permission(permissions, "sinas.packages.read:own"):
        set_permission_used(request, "sinas.packages.read:own", has_perm=False)
        raise HTTPException(status_code=403, detail="Not authorized to view packages")
    set_permission_used(request, "sinas.packages.read:own", has_perm=True)

    service = PackageService(db)
    return await _with_status(db, await service.list_packages(), PackageListResponse)


@router.get("/catalog", response_model=list[CatalogEntry])
async def package_catalog(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user_data: tuple = Depends(get_current_user_with_permissions),
):
    """Every package the active package repositories offer, with what is
    installed of each and whether an update is published."""
    user_id, permissions = current_user_data

    if not check_permission(permissions, "sinas.packages.read:own"):
        set_permission_used(request, "sinas.packages.read:own", has_perm=False)
        raise HTTPException(status_code=403, detail="Not authorized to view packages")
    set_permission_used(request, "sinas.packages.read:own", has_perm=True)

    from app.services import package_repositories as repos

    return await repos.catalog(db)


@router.get("/{name}", response_model=PackageResponse)
async def get_package(
    request: Request,
    name: str,
    db: AsyncSession = Depends(get_db),
    current_user_data: tuple = Depends(get_current_user_with_permissions),
):
    """Get package details."""
    user_id, permissions = current_user_data

    if not check_permission(permissions, "sinas.packages.read:own"):
        set_permission_used(request, "sinas.packages.read:own", has_perm=False)
        raise HTTPException(status_code=403, detail="Not authorized to view packages")
    set_permission_used(request, "sinas.packages.read:own", has_perm=True)

    service = PackageService(db)
    package = await service.get_package(name)
    if not package:
        raise HTTPException(status_code=404, detail=f"Package '{name}' not found")

    (shown,) = await _with_status(db, [package], PackageResponse)
    return shown


@router.delete("/{name}", status_code=status.HTTP_204_NO_CONTENT)
async def uninstall_package(
    request: Request,
    name: str,
    db: AsyncSession = Depends(get_db),
    current_user_data: tuple = Depends(get_current_user_with_permissions),
):
    """Uninstall a package and delete all its managed resources.

    The org's overlays on its resources stay, dormant (GET
    /api/v1/overlays?package=<name> lists them): they apply again once the
    same package is installed under this name."""
    user_id, permissions = current_user_data

    if not check_permission(permissions, "sinas.packages.delete:all"):
        set_permission_used(request, "sinas.packages.delete:all", has_perm=False)
        raise HTTPException(status_code=403, detail="Not authorized to uninstall packages")
    set_permission_used(request, "sinas.packages.delete:all", has_perm=True)

    service = PackageService(db)
    try:
        deleted_counts = await service.uninstall(name, actor_user_id=str(user_id))
    except PackageInUse as e:
        # Installed packages require it: uninstall those first.
        raise HTTPException(
            status_code=409, detail={"message": str(e), "required_by": e.dependents}
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))

    return None


@router.post("/{install_name}/detach", response_model=PackageDetachResponse)
async def detach_resource(
    request: Request,
    install_name: str,
    body: PackageDetachRequest,
    db: AsyncSession = Depends(get_db),
    current_user_data: tuple = Depends(get_current_user_with_permissions),
):
    """Detach one resource from the package installed as `install_name`.

    A package's resources can't be edited or deleted directly (409). Detached,
    the resource is a manual one with the values it has: the package no
    longer upgrades it, and uninstalling the package leaves it. Recorded in
    change history (cause "detach"); `adoptUnmanaged` on a later install takes
    it back. Needs sinas.<kind>/<namespace>/<name>.detach:all (for kinds
    without a namespace: sinas.<kind>.detach:all)."""
    from app.services.package_service import (
        NotDetachable,
        detach_permission,
        detachable_applier,
    )

    user_id, permissions = current_user_data
    applier = detachable_applier(body.kind)
    if applier is None:
        raise HTTPException(
            status_code=400, detail=f"Resources of kind '{body.kind}' can't belong to a package"
        )
    perm = detach_permission(applier, body.key)
    if not check_permission(permissions, perm):
        set_permission_used(request, perm, has_perm=False)
        raise HTTPException(
            status_code=403, detail=f"Not authorized to detach this resource (needs {perm})"
        )
    set_permission_used(request, perm, has_perm=True)

    service = PackageService(db)
    try:
        row, revision = await service.detach(install_name, applier, body.key, str(user_id))
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except NotDetachable as e:
        raise HTTPException(status_code=409, detail=str(e))
    return PackageDetachResponse(
        kind=applier.kind,
        key=applier.key_of_row(row),
        install_name=install_name,
        package_name=row.detached_from.get("package_name"),
        detached_from=row.detached_from,
        revision_id=revision.id if revision is not None else None,
    )


@router.get("/{name}/export")
async def export_package(
    request: Request,
    name: str,
    db: AsyncSession = Depends(get_db),
    current_user_data: tuple = Depends(get_current_user_with_permissions),
):
    """Export a package's YAML."""
    user_id, permissions = current_user_data

    if not check_permission(permissions, "sinas.packages.read:own"):
        set_permission_used(request, "sinas.packages.read:own", has_perm=False)
        raise HTTPException(status_code=403, detail="Not authorized to export packages")
    set_permission_used(request, "sinas.packages.read:own", has_perm=True)

    service = PackageService(db)
    try:
        yaml_content = await service.export_package(name)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))

    return PlainTextResponse(yaml_content, media_type="text/yaml")
