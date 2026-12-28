"""Owner-controlled authority changes for personal graph claims."""

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field

import user_rules
from auth import get_current_user


class Instruction(BaseModel):
    content: str = Field(min_length=1, max_length=4000)
    knowledge_id: str | None = Field(default=None, min_length=1, max_length=512)


class EditInstruction(BaseModel):
    content: str = Field(min_length=1, max_length=4000)
    alias_text: str | None = Field(default=None, max_length=256)
    target_text: str | None = Field(default=None, max_length=512)


def create_rules_router():
    def private(response: Response):
        response.headers["Cache-Control"] = "no-store"

    router = APIRouter(prefix="/mobile/rules", tags=["rules"], dependencies=[Depends(private)])

    @router.get("")
    def listing(user=Depends(get_current_user)):
        return {"rules": user_rules.list_rules(user["email"])}

    @router.post("")
    def create(body: Instruction, user=Depends(get_current_user)):
        try:
            return user_rules.write_instruction(
                user["email"], body.content, promote=body.knowledge_id
            )
        except ValueError as exc:
            raise HTTPException(409, "Refresh and review the fact before saving.") from exc

    @router.patch("/{rule_id}")
    def update(rule_id: str, body: EditInstruction, user=Depends(get_current_user)):
        payload = {}
        if body.alias_text and body.target_text:
            payload = {
                "alias_text": body.alias_text.strip(),
                "target_text": body.target_text.strip(),
            }
        try:
            return user_rules.write_instruction(
                user["email"], body.content, rule_id=rule_id, edit=True, payload=payload
            )
        except ValueError as exc:
            raise HTTPException(409, "Check the instruction and try again.") from exc

    @router.post("/{rule_id}/demote")
    def demote(rule_id: str, user=Depends(get_current_user)):
        if not user_rules.release_instruction(user["email"], rule_id):
            raise HTTPException(404, "Instruction not found")
        return {"ok": True}

    @router.delete("/{rule_id}", status_code=204)
    def remove(rule_id: str, user=Depends(get_current_user)):
        if not user_rules.delete_rule(user["email"], rule_id):
            raise HTTPException(404, "Instruction not found")
        return Response(status_code=204, headers={"Cache-Control": "no-store"})

    return router
