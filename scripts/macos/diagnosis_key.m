/* Optional macOS setup for the local diagnosis service. This helper never reads
 * stored secret data. Only the user can explicitly add or replace a credential. */
#import <Cocoa/Cocoa.h>
#import <Security/Security.h>
static NSDictionary *query(void) {
    return @{
        (__bridge id)kSecClass : (__bridge id)kSecClassGenericPassword,
        (__bridge id)kSecAttrAccount : @"DEEPSEEK_API_KEY",
        (__bridge id)kSecAttrService : @"cn.local.ashare-diagnosis.deepseek",
        (__bridge id)kSecAttrSynchronizable : @NO
    };
}
static OSStatus status(void) {
    NSMutableDictionary *q = [query() mutableCopy];
    q[(__bridge id)kSecReturnAttributes] = @YES;
    CFTypeRef result = NULL;
    OSStatus s = SecItemCopyMatching((__bridge CFDictionaryRef)q, &result);
    if (result)
        CFRelease(result);
    return s;
}
static BOOL valid(NSString *s) {
    if (s.length < 16 || s.length > 512 || ![s hasPrefix:@"sk-"])
        return NO;
    for (NSUInteger i = 0; i < s.length; i++)
        if ([s characterAtIndex:i] < 33 || [s characterAtIndex:i] > 126)
            return NO;
    return YES;
}
static BOOL ask(NSString *title, NSString *msg, NSString *confirm) {
    NSAlert *a = [NSAlert new];
    a.messageText = title;
    a.informativeText = msg;
    [a addButtonWithTitle:confirm ?: @"完成"];
    if (confirm)
        [a addButtonWithTitle:@"取消"];
    return [a runModal] == NSAlertFirstButtonReturn;
}
int main(int argc, const char *argv[]) {
    @autoreleasepool {
        if (argc > 1) {
            if (!strcmp(argv[1], "--status")) {
                OSStatus s = status();
                puts(s == errSecSuccess        ? "configured"
                     : s == errSecItemNotFound ? "absent"
                                               : "unknown");
                return 0;
            }
            if (!strcmp(argv[1], "--self-test"))
                return valid([@"sk-" stringByAppendingString:@"example-for-test"]) &&
                               !valid(@"sk-t") && !valid(@"sk-no spaces")
                           ? 0
                           : 1;
            if (strncmp(argv[1], "-psn_", 5))
                return 2;
        }
        NSApplication *app = [NSApplication sharedApplication];
        [app setActivationPolicy:NSApplicationActivationPolicyRegular];
        NSMenu *menu = [NSMenu new], *edit = [NSMenu new], *file = [NSMenu new];
        NSMenuItem *fi = [menu addItemWithTitle:@"诊股" action:NULL keyEquivalent:@""];
        [fi setSubmenu:file];
        [file addItemWithTitle:@"退出" action:@selector(terminate:) keyEquivalent:@"q"];
        NSMenuItem *mi = [menu addItemWithTitle:@"编辑" action:NULL keyEquivalent:@""];
        [mi setSubmenu:edit];
        [edit addItemWithTitle:@"粘贴" action:@selector(paste:) keyEquivalent:@"v"];
        [edit addItemWithTitle:@"全选" action:@selector(selectAll:) keyEquivalent:@"a"];
        [app setMainMenu:menu];
        [app finishLaunching];
        [app activateIgnoringOtherApps:YES];
        while (YES) {
            @autoreleasepool {
                NSAlert *a = [NSAlert new];
                a.messageText = @"A 股诊断　·　DeepSeek API 密钥";
                a.informativeText =
                    @"用于新闻和公告的文本分析。仅保存在此 Mac 的登录钥匙串，不会写入网页或 "
                    @"Git。保存时不联网，不产生 API 费用。";
                NSSecureTextField *f =
                    [[NSSecureTextField alloc] initWithFrame:NSMakeRect(0, 0, 374, 30)];
                f.placeholderString = @"粘贴 sk- 开头的 API Key";
                [a setAccessoryView:f];
                [a addButtonWithTitle:@"存入钥匙串"];
                [a addButtonWithTitle:@"取消"];
                [a.window setInitialFirstResponder:f];
                [a.window setLevel:NSFloatingWindowLevel];
                if ([a runModal] != NSAlertFirstButtonReturn) {
                    f.stringValue = @"";
                    return 0;
                }
                NSString *s = [f.stringValue
                    stringByTrimmingCharactersInSet:[NSCharacterSet
                                                        whitespaceAndNewlineCharacterSet]];
                f.stringValue = @"";
                if (!valid(s)) {
                    if (!ask(@"请检查密钥格式", @"请粘贴完整密钥，不要包含引号、空格或网址。",
                             @"重新输入"))
                        return 0;
                    continue;
                }
                NSData *data = [s dataUsingEncoding:NSUTF8StringEncoding];
                NSMutableDictionary *q = [query() mutableCopy];
                q[(__bridge id)kSecValueData] = data;
                q[(__bridge id)kSecAttrLabel] = @"A 股诊断 · DeepSeek 新闻分析";
                OSStatus result = SecItemAdd((__bridge CFDictionaryRef)q, NULL);
                if (result == errSecDuplicateItem) {
                    if (!ask(@"钥匙串已保存过此项目的密钥", @"覆盖后将无法从此处恢复旧密钥。",
                             @"替换本机密钥"))
                        return 0;
                    result = SecItemUpdate((__bridge CFDictionaryRef)query(),
                                           (__bridge CFDictionaryRef)
                                               @{(__bridge id)kSecValueData : data});
                }
                if (result != errSecSuccess) {
                    ask(@"未保存密钥",
                        [NSString stringWithFormat:@"请检查登录钥匙串是否解锁。系统状态码 %d。",
                                                   (int)result],
                        nil);
                    return 1;
                }
                ask(@"已存入本机钥匙串",
                    @"已保存，尚未发送任何数据或验证余额。可在「钥匙串访问」中搜索「DeepSeek "
                    @"新闻分析」进行管理。",
                    nil);
                return 0;
            }
        }
    }
}
