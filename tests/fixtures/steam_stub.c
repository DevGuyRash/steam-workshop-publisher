#include <stdbool.h>
#include <stdint.h>
#include <stdlib.h>
#include <stdio.h>
#include <string.h>

#ifdef _WIN32
#define API __declspec(dllexport)
#pragma pack(push, 8)
#else
#define API __attribute__((visibility("default")))
#pragma pack(push, 4)
#endif
typedef struct { int32_t result; bool legal; uint64_t item; } UpdateResult;
typedef struct { int32_t result; uint64_t item; uint64_t child; } DependencyResult;
typedef struct { int32_t result; uint64_t item; bool legal; } CreateResult;
#pragma pack(pop)
typedef struct { const char **strings; int32_t count; } StringArray;

static int mode, shutdowns, submits, callbacks;
static uint32_t app;
static uint64_t item;
static char content[4096], notes[65537], description[8001], title[129];
static int described, titled, contented, added, removed, last_kind;
static uint64_t last_parent, last_child, removed_child, added_child;
static char tags[1024], preview[4096];
static int created, created_type, tag_count, visibility = -1, previewed;
API void test_reset(int value) { mode=value; shutdowns=submits=callbacks=0; app=0; item=0; content[0]=notes[0]=description[0]=title[0]=0; described=titled=contented=added=removed=last_kind=0; last_parent=last_child=removed_child=added_child=0; tags[0]=preview[0]=0; created=created_type=tag_count=previewed=0; visibility=-1; }
API int test_created(void) { return created; }
API int test_created_type(void) { return created_type; }
API const char *test_tags(void) { return tags; }
API int test_tag_count(void) { return tag_count; }
API int test_visibility(void) { return visibility; }
API const char *test_preview(void) { return preview; }
API int test_previewed(void) { return previewed; }
API uint64_t SteamAPI_ISteamUGC_CreateItem(void *self,uint32_t app_id,int type) {
    (void)self; created++; app=app_id; created_type=type; return mode==18 ? 0 : UINT64_C(9876543212347);
}
API bool SteamAPI_ISteamUGC_SetItemTags(void *self,uint64_t handle,const StringArray *value,bool admin) {
    (void)self; (void)handle; (void)admin; tags[0]=0; tag_count=value->count;
    for (int i=0;i<value->count;i++) { if (i) strncat(tags,";",sizeof(tags)-strlen(tags)-1); strncat(tags,value->strings[i],sizeof(tags)-strlen(tags)-1); }
    return true;
}
API bool SteamAPI_ISteamUGC_SetItemVisibility(void *self,uint64_t handle,int value) { (void)self; (void)handle; visibility=value; return true; }
API bool SteamAPI_ISteamUGC_SetItemPreview(void *self,uint64_t handle,const char *value) {
    (void)self; (void)handle; previewed++; strncpy(preview,value,sizeof(preview)-1); return true;
}
API const char *test_title(void) { return title; }
API int test_titled(void) { return titled; }
API int test_contented(void) { return contented; }
API int test_added(void) { return added; }
API int test_removed(void) { return removed; }
API uint64_t test_removed_child(void) { return removed_child; }
API uint64_t test_added_child(void) { return added_child; }
API uint64_t test_dependency_parent(void) { return last_parent; }
API int test_shutdowns(void) { return shutdowns; }
API int test_submits(void) { return submits; }
API uint32_t test_app(void) { return app; }
API uint64_t test_item(void) { return item; }
API const char *test_content(void) { return content; }
API const char *test_notes(void) { return notes; }
API const char *test_description(void) { return description; }
API int test_described(void) { return described; }
API bool SteamAPI_IsSteamRunning(void) { return mode!=1; }
API int SteamAPI_InitFlat(char *error) {
    const char *forced = getenv("WORKSHOP_TEST_MODE"); /* lets a CLI test choose a mode inside its isolated worker */
    if (forced != NULL) mode = atoi(forced);
    strcpy(error,"private-native-error-canary"); return mode==3 ? 2 : 0;
}
API void SteamAPI_Shutdown(void) { shutdowns++; }
API void *SteamAPI_SteamUser_v023(void) { return (void *)(uintptr_t)1; }
API void *SteamAPI_SteamUtils_v010(void) { return (void *)(uintptr_t)2; }
API void *SteamAPI_SteamUGC_v021(void) { return (void *)(uintptr_t)3; }
API bool SteamAPI_ISteamUser_BLoggedOn(void *self) { (void)self; return mode!=2 && !(mode==11 && callbacks>0); }
API uint32_t SteamAPI_ISteamUtils_GetAppID(void *self) {
    (void)self; const char *forced = getenv("WORKSHOP_TEST_APP_ID");
    return mode==4 ? 441 : forced != NULL ? (uint32_t)strtoul(forced, NULL, 10) : 440;
}
API uint64_t SteamAPI_ISteamUGC_StartItemUpdate(void *self,uint32_t app_id,uint64_t item_id) {
    (void)self; app=app_id; item=item_id; return UINT64_C(9876543212345);
}
API bool SteamAPI_ISteamUGC_SetItemContent(void *self,uint64_t handle,const char *value) {
    (void)self; (void)handle; contented++; strncpy(content,value,sizeof(content)-1); return mode!=12;
}
API bool SteamAPI_ISteamUGC_SetItemDescription(void *self,uint64_t handle,const char *value) {
    (void)self; (void)handle; described++; strncpy(description,value,sizeof(description)-1); return mode!=13;
}
API bool SteamAPI_ISteamUGC_SetItemTitle(void *self,uint64_t handle,const char *value) {
    (void)self; (void)handle; titled++; strncpy(title,value,sizeof(title)-1); return mode!=14;
}
static void record_dependency(const char *operation, uint64_t parent, uint64_t child) {
    const char *record = getenv("WORKSHOP_TEST_DEPENDENCY_RECORD");
    if (record != NULL) {
        FILE *out = fopen(record, "a");
        if (out != NULL) {
            fprintf(out, "%s %llu %llu\n", operation, (unsigned long long)parent, (unsigned long long)child);
            fclose(out);
        }
    }
}
API uint64_t SteamAPI_ISteamUGC_AddDependency(void *self,uint64_t parent,uint64_t child) {
    record_dependency("add", parent, child);
    (void)self; added++; added_child=child; last_parent=parent; last_child=child; last_kind=3412; return mode==15 ? 0 : UINT64_C(55);
}
API uint64_t SteamAPI_ISteamUGC_RemoveDependency(void *self,uint64_t parent,uint64_t child) {
    record_dependency("remove", parent, child);
    (void)self; removed++; removed_child=child; last_parent=parent; last_child=child; last_kind=3413; return mode==15 ? 0 : UINT64_C(56);
}
API uint64_t SteamAPI_ISteamUGC_SubmitItemUpdate(void *self,uint64_t handle,const char *value) {
    (void)self; (void)handle; submits++; strncpy(notes,value,sizeof(notes)-1);
    const char *record = getenv("WORKSHOP_TEST_RECORD"); /* what a CLI test's isolated worker submitted */
    if (record != NULL) {
        FILE *out = fopen(record, "w");
        if (out != NULL) {
            fprintf(out, "submits=%d\ncreated=%d\ntype=%d\napp=%u\nitem=%llu\ntitle=%s\ntags=%s\nvisibility=%d\npreview=%s\ncontent=%s\ndescription=%s\n",
                    submits, created, created_type, app, (unsigned long long)item, title, tags, visibility, preview, content, description);
            fclose(out);
        }
    } return mode==5 ? 0 : UINT64_C(9876543212346);
}
API void SteamAPI_RunCallbacks(void) { callbacks++; }
API bool SteamAPI_ISteamUtils_IsAPICallCompleted(void *self,uint64_t call,bool *failed) {
    /* Mode 20 returns the new ID, then leaves only the submitted update pending for cancellation. */
    (void)self; *failed=false; return mode!=10 && mode!=11 && !(mode==20 && call==UINT64_C(9876543212346));
}
API bool SteamAPI_ISteamUtils_GetAPICallResult(void *self,uint64_t call,void *buffer,int size,int expected,bool *failed) {
    (void)self; (void)call;
    if (expected==3412 || expected==3413) {
        if (expected!=last_kind || size!=(int)sizeof(DependencyResult)) return false;
        DependencyResult *dependency=(DependencyResult *)buffer;
        *failed=false;
        const char *fail = getenv("WORKSHOP_TEST_DEPENDENCY_FAILURE");
        bool fail_child = fail != NULL && last_child == 22;
        dependency->result = (mode == 16 || (fail_child && strcmp(fail, "reject") == 0)) ? 15 : 1;
        dependency->item = last_parent;
        dependency->child = (mode == 17 || (fail_child && strcmp(fail, "wrong-id") == 0)) ? last_child + 1 : last_child;
        return true;
    }
    if (expected==3403) {
        if (size!=(int)sizeof(CreateResult)) return false;
        CreateResult *made=(CreateResult *)buffer;
        *failed=false; made->result=1; made->legal=false; made->item=mode==19 ? 0 : UINT64_C(4242424242424);
        return true;
    }
    if (expected!=3404 || size!=(int)sizeof(UpdateResult)) return false;
    UpdateResult *result=(UpdateResult *)buffer;
    *failed=mode==6;
    result->result=mode==7 ? 15 : 1; result->legal=mode==9; result->item=mode==8 ? item+1 : item;
    return true;
}
