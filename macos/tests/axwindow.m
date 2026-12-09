#import <Cocoa/Cocoa.h>
#import <ApplicationServices/ApplicationServices.h>

static id attribute(AXUIElementRef element, CFStringRef key) {
    CFTypeRef value = NULL;
    if (AXUIElementCopyAttributeValue(element, key, &value) != kAXErrorSuccess) return nil;
    return CFBridgingRelease(value);
}

static BOOL visit(AXUIElementRef element, NSString *action, int depth, NSMutableSet *seen) {
    if (depth > 24 || [seen containsObject:(__bridge id)element]) return NO;
    [seen addObject:(__bridge id)element];
    NSString *role = attribute(element, kAXRoleAttribute);
    NSString *title = attribute(element, kAXTitleAttribute);
    NSString *description = attribute(element, kAXDescriptionAttribute);
    if ([action isEqual:@"list"]) {
        id value = attribute(element, kAXValueAttribute);
        printf("%s %s %s %s\n", role.UTF8String ?: "", title.UTF8String ?: "",
               description.UTF8String ?: "", [value isKindOfClass:NSString.class] ? [value UTF8String] : "");
    }
    if ([role isEqual:@"AXButton"] && ([title isEqual:action] || [description isEqual:action]) &&
        [attribute(element, kAXEnabledAttribute) boolValue]) {
        return AXUIElementPerformAction(element, kAXPressAction) == kAXErrorSuccess;
    }
    for (id child in attribute(element, kAXChildrenAttribute)) {
        if (visit((__bridge AXUIElementRef)child, action, depth + 1, seen)) return YES;
    }
    return NO;
}

int main(int argc, char **argv) {
    @autoreleasepool {
        if (argc != 3) return 2;
        AXUIElementRef app = AXUIElementCreateApplication(atoi(argv[1]));
        NSString *action = @(argv[2]);
        BOOL success = [action isEqual:@"list"];
        for (id window in attribute(app, kAXWindowsAttribute)) {
            if (visit((__bridge AXUIElementRef)window, action, 0, [NSMutableSet set])) {
                success = YES;
                break;
            }
        }
        CFRelease(app);
        return success ? 0 : 1;
    }
}
