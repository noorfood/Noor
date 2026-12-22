from django.shortcuts import render, redirect
from accounts.mixins import role_required, get_current_user
from .models import MasterRecord
from .services import create_with_duplicate_check
@role_required('manager','md','sales_manager','store_officer','production_officer')
def master_list(request):
    kind=request.GET.get('kind','customer')
    if request.method=='POST':
        rec,created=create_with_duplicate_check(kind,request.POST.get('name','').strip(),request.POST.get('phone','').strip(),state=request.POST.get('state',''))
        return redirect(f'/masterdata/?kind={kind}')
    return render(request,'masterdata/list.html',{'current_user':get_current_user(request),'kind':kind,'records':MasterRecord.objects.filter(kind=kind,status='active')})
