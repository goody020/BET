"""Admin-only control; resumption never checks the provider or spends credits."""
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from app import engine, User
from admin import require_admin
import odds_shared_guard as guard

router = APIRouter(prefix='/admin/odds-guard', tags=['admin'])

class ResumeRequest(BaseModel):
    confirmation: str

@router.get('/status')
def status(user: User = Depends(require_admin)):
    return guard.status(engine)

@router.post('/resume')
def resume(body: ResumeRequest, user: User = Depends(require_admin)):
    if body.confirmation != 'I verified the available credits':
        raise HTTPException(status_code=400, detail='Verify provider credits first')
    if not guard.resume(engine):
        raise HTTPException(status_code=409, detail='An in-flight reservation must not be reset here')
    return guard.status(engine)
