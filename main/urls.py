from django.urls import path
from . import views

urlpatterns = [
    path('', views.index, name='index'),
    path('data_butb/', views.form_data_butb, name='form_data'),
    path('status_butb/', views.status_butb, name='status_butb'),
    path('cancel_butb/', views.cancel_butb, name='cancel_butb'),
    path('delete_butb/', views.delete_butb, name='delete'),
    path('delete_all_butb/', views.delete_all_butb, name='delete_all'),
    path('complete_butb/', views.complete_butb, name='complete'),
    path('data_zaku/', views.form_data_zaku, name='form_data_zaku'),
    path('status_zaku/', views.status_zaku, name='status_zaku'),
    path('cancel_zaku/', views.cancel_zaku, name='cancel_zaku'),
    path('delete_all_zaku/', views.delete_all_zaku, name='delete_all_zaku'),
    path('complete_zaku/', views.complete_zaku, name='complete_zaku'),
    path('complete_all_zaku/', views.complete_all_zaku, name='complete_all_zaku'),
    path('ai_start/', views.ai_start_zaku, name='ai_start'),
    path('ai_start_butb/', views.ai_start_butb, name='ai_start_butb'),
    path('data_ice/', views.form_data_ice, name='form_data_ice'),
    path('status_ice/', views.status_ice, name='status_ice'),
    path('cancel_ice/', views.cancel_ice, name='cancel_ice'),
    path('delete_all_ice/', views.delete_all_ice, name='delete_all_ice'),
    path('complete_ice/', views.complete_ice, name='complete_ice'),
    path('complete_all_ice/', views.complete_all_ice, name='complete_all_ice')
]