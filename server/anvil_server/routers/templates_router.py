"""Job templates (attack profiles) router."""
from __future__ import annotations
import json
from typing import Optional

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..database import get_db
from ..models.template import JobTemplate
from ..models.wordlist import Wordlist, Rule
from ..models.user import User
from ..services.auth_service import require_analyst
from ..services import audit_service
from ..hashcat_modes import HASHCAT_MODES, FAVOURITE_MODES
from .. import templates

router = APIRouter(prefix="/templates")


@router.get("", response_class=HTMLResponse)
async def list_templates(
    request: Request,
    user: User = Depends(require_analyst),
    db: AsyncSession = Depends(get_db),
):
    tmpl_list = (await db.execute(select(JobTemplate).order_by(JobTemplate.name))).scalars().all()
    return templates.TemplateResponse(request, "templates_mgr/list.html", {
        "user": user, "templates": tmpl_list,
    })


@router.get("/new", response_class=HTMLResponse)
async def new_template_form(
    request: Request,
    user: User = Depends(require_analyst),
    db: AsyncSession = Depends(get_db),
):
    wordlists = (await db.execute(select(Wordlist).order_by(Wordlist.name))).scalars().all()
    rules = (await db.execute(select(Rule).order_by(Rule.name))).scalars().all()
    return templates.TemplateResponse(request, "templates_mgr/form.html", {
        "user": user, "template": None,
        "wordlists": wordlists, "rules": rules,
        "hashcat_modes": HASHCAT_MODES, "favourite_modes": FAVOURITE_MODES,
    })


@router.post("/new")
async def create_template(
    request: Request,
    user: User = Depends(require_analyst),
    db: AsyncSession = Depends(get_db),
    name: str = Form(...),
    description: str = Form(""),
    attack_mode: int = Form(0),
    hash_type: Optional[int] = Form(None),
    wordlist_id: Optional[int] = Form(None),
    rule_ids: str = Form(""),              # JSON array of rule IDs
    mask: Optional[str] = Form(None),
    extra_flags: Optional[str] = Form(None),
):
    rule_list = json.loads(rule_ids) if rule_ids.strip() else []
    t = JobTemplate(
        name=name, description=description or None,
        attack_mode=attack_mode, hash_type=hash_type,
        wordlist_id=wordlist_id, rules_json=rule_list or None,
        mask=mask or None,
        extra_flags=extra_flags or None, created_by_id=user.id,
    )
    db.add(t)
    await db.flush()
    await audit_service.log_action(db, "template_created", user_id=user.id,
                                    resource_type="template", resource_id=t.id)
    return RedirectResponse("/templates", status_code=302)


@router.get("/{template_id}/edit", response_class=HTMLResponse)
async def edit_template_form(
    template_id: int,
    request: Request,
    user: User = Depends(require_analyst),
    db: AsyncSession = Depends(get_db),
):
    t = await db.get(JobTemplate, template_id)
    if not t:
        raise HTTPException(status_code=404)
    wordlists = (await db.execute(select(Wordlist).order_by(Wordlist.name))).scalars().all()
    rules = (await db.execute(select(Rule).order_by(Rule.name))).scalars().all()
    return templates.TemplateResponse(request, "templates_mgr/form.html", {
        "user": user, "template": t,
        "wordlists": wordlists, "rules": rules,
        "hashcat_modes": HASHCAT_MODES, "favourite_modes": FAVOURITE_MODES,
    })


@router.post("/{template_id}/edit")
async def update_template(
    template_id: int,
    request: Request,
    user: User = Depends(require_analyst),
    db: AsyncSession = Depends(get_db),
    name: str = Form(...),
    description: str = Form(""),
    attack_mode: int = Form(0),
    hash_type: Optional[int] = Form(None),
    wordlist_id: Optional[int] = Form(None),
    rule_ids: str = Form(""),              # JSON array of rule IDs
    mask: Optional[str] = Form(None),
    extra_flags: Optional[str] = Form(None),
):
    t = await db.get(JobTemplate, template_id)
    if not t:
        raise HTTPException(status_code=404)

    # Guard the unique-name constraint so a clash re-renders the form with a
    # message instead of raising an IntegrityError / 500.
    clash = (await db.execute(
        select(JobTemplate).where(JobTemplate.name == name, JobTemplate.id != template_id)
    )).scalar_one_or_none()
    if clash:
        wordlists = (await db.execute(select(Wordlist).order_by(Wordlist.name))).scalars().all()
        rules = (await db.execute(select(Rule).order_by(Rule.name))).scalars().all()
        return templates.TemplateResponse(request, "templates_mgr/form.html", {
            "user": user, "template": t,
            "wordlists": wordlists, "rules": rules,
            "hashcat_modes": HASHCAT_MODES, "favourite_modes": FAVOURITE_MODES,
            "error": f"Another template is already named “{name}”. Choose a different name.",
        }, status_code=400)

    rule_list = json.loads(rule_ids) if rule_ids.strip() else []
    t.name = name
    t.description = description or None
    t.attack_mode = attack_mode
    t.hash_type = hash_type
    t.wordlist_id = wordlist_id
    t.rules_json = rule_list or None
    t.mask = mask or None
    t.extra_flags = extra_flags or None
    await audit_service.log_action(db, "template_updated", user_id=user.id,
                                    resource_type="template", resource_id=t.id)
    return RedirectResponse("/templates", status_code=302)


@router.post("/{template_id}/delete")
async def delete_template(
    template_id: int,
    request: Request,
    user: User = Depends(require_analyst),
    db: AsyncSession = Depends(get_db),
):
    t = await db.get(JobTemplate, template_id)
    if not t:
        raise HTTPException(status_code=404)
    await db.delete(t)
    await audit_service.log_action(db, "template_deleted", user_id=user.id,
                                    resource_type="template", resource_id=template_id)
    return RedirectResponse("/templates", status_code=302)
