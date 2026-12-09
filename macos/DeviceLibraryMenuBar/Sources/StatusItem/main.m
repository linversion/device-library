#import <AppKit/AppKit.h>
#import <sys/socket.h>
#import <fcntl.h>
#import <malloc/malloc.h>
#import <unistd.h>

// All state belongs to the main queue. Only one summary request may be in flight.
@interface StatusItem : NSObject <NSApplicationDelegate>
@end

@implementation StatusItem {
    NSStatusItem *_item;
    NSString *_symbol, *_cli;
    NSURL *_helper;
    NSArray<NSString *> *_launchArguments;
    NSTimer *_timer;
    NSTask *_panel;
    NSFileHandle *_link, *_cache;
    NSMutableData *_pending;
    NSMutableDictionary *_messages;
    NSMutableSet *_busy;
    NSUInteger _generation;
    BOOL _closing, _reopen, _reading, _refreshPending, _legacy;
}

static NSString *cliPath(void) {
    NSProcessInfo *info = NSProcessInfo.processInfo;
    NSMutableArray *paths = [NSMutableArray array];
    NSString *override = info.environment[@"DEVICE_LIBRARY_CLI"];
    if (override) [paths addObject:override];
    [paths addObjectsFromArray:@[[NSHomeDirectory() stringByAppendingPathComponent:@".local/bin/device-library"],
                                 @"/opt/homebrew/bin/device-library", @"/usr/local/bin/device-library"]];
    for (NSString *dir in [info.environment[@"PATH"] componentsSeparatedByString:@":"])
        [paths addObject:[dir stringByAppendingPathComponent:@"device-library"]];
    for (NSString *p in paths) if ([NSFileManager.defaultManager isExecutableFileAtPath:p]) return p;
    return nil;
}

- (void)applicationDidFinishLaunching:(NSNotification *)note {
    NSArray *args = NSProcessInfo.processInfo.arguments;
    if (args.count < 2) { [NSApp terminate:nil]; return; }
    _helper = [NSURL fileURLWithPath:args[1]];
    _launchArguments = [args subarrayWithRange:NSMakeRange(2, args.count - 2)];
    _cli = cliPath();
    _busy = [NSMutableSet set];
    _messages = [NSMutableDictionary dictionary];
    _item = [NSStatusBar.systemStatusBar statusItemWithLength:NSSquareStatusItemLength];
    _item.button.target = self;
    _item.button.action = @selector(toggle:);
    [self display:@"normal"];
}

- (void)display:(NSString *)status {
    NSString *symbol = [status isEqual:@"normal"] ? @"square.on.square" :
        [status isEqual:@"attention"] ? @"exclamationmark.triangle.fill" : @"exclamationmark.circle";
    if ([_symbol isEqual:symbol]) return;
    _symbol = symbol;
    NSBundle *resources = [NSBundle bundleWithURL:[[_helper URLByDeletingLastPathComponent]
        URLByAppendingPathComponent:@"DeviceLibraryMenuBar_DeviceLibraryMenuBar.bundle"]];
    if (!resources) resources = [NSBundle bundleWithURL:[NSBundle.mainBundle.resourceURL URLByAppendingPathComponent:@"DeviceLibraryMenuBar_DeviceLibraryMenuBar.bundle"]];
    NSString *title = [resources localizedStringForKey:@"Device Library" value:@"Device Library" table:nil] ?: @"Device Library";
    _item.button.image = [NSImage imageWithSystemSymbolName:symbol accessibilityDescription:title];
}

- (void)run:(NSURL *)exe arguments:(NSArray *)args timeout:(NSTimeInterval)timeout
     result:(void (^)(NSDictionary *, int))done {
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_UTILITY, 0), ^{
        NSTask *task = [[NSTask alloc] init];
        task.executableURL = exe;
        task.arguments = args;
        NSPipe *out = [NSPipe pipe];
        task.standardOutput = out;
        task.standardError = NSFileHandle.fileHandleWithNullDevice;
        task.standardInput = NSFileHandle.fileHandleWithNullDevice;
        NSDictionary *reply = nil;
        int code = -1;
        if (exe && [task launchAndReturnError:nil]) {
            dispatch_source_t deadline = dispatch_source_create(DISPATCH_SOURCE_TYPE_TIMER, 0, 0, dispatch_get_global_queue(QOS_CLASS_UTILITY, 0));
            dispatch_source_set_timer(deadline, dispatch_time(DISPATCH_TIME_NOW, (int64_t)(timeout*NSEC_PER_SEC)), DISPATCH_TIME_FOREVER, 0);
            dispatch_source_set_event_handler(deadline, ^{ if (task.running) [task terminate]; });
            dispatch_resume(deadline);
            NSData *bytes = out.fileHandleForReading.readDataToEndOfFile;
            [task waitUntilExit];
            dispatch_source_cancel(deadline);
            id parsed = bytes.length ? [NSJSONSerialization JSONObjectWithData:bytes options:0 error:nil] : nil;
            if ([parsed isKindOfClass:NSDictionary.class]) reply = parsed;
            code = task.terminationStatus;
        }
        dispatch_async(dispatch_get_main_queue(), ^{ done(reply, code); });
    });
}

- (void)refresh {
    if (_panel) { [self send:@{@"action":@"refresh"}]; return; }
    if (_reading) { _refreshPending = YES; return; }
    _reading = YES;
    NSUInteger generation = _generation;
    NSURL *exe = _legacy ? _helper : (_cli ? [NSURL fileURLWithPath:_cli] : nil);
    NSArray *args = _legacy ? [@[@"--legacy-status"] arrayByAddingObjectsFromArray:_launchArguments] : @[@"menu-status"];
    [self run:exe arguments:args timeout:30 result:^(NSDictionary *reply, int code) {
        self->_reading = NO;
        if (self->_refreshPending) {
            self->_refreshPending = NO;
            [self refresh];
            return;
        }
        if (generation != self->_generation || self->_panel) return;
        NSDictionary *result = [reply[@"result"] isKindOfClass:NSDictionary.class] ? reply[@"result"] : nil;
        BOOL unsupported = [reply[@"reason"] isEqual:@"unsupported_coordinator_operation"] ||
                           [reply[@"reason"] isEqual:@"unknown_command"];
        if (!self->_legacy && ((code == 2 && !reply) || unsupported ||
            ([reply[@"ok"] boolValue] && !result[@"status"]))) {
            self->_legacy = YES;
            [self refresh];
            return;
        }
        NSString *status = self->_legacy ? reply[@"status"] : result[@"status"];
        [self display:code == 0 ? status : @"degraded"];
    }];
}

- (void)send:(NSDictionary *)message {
    if (!_link) return;
    NSMutableData *line = [[NSJSONSerialization dataWithJSONObject:message options:0 error:nil] mutableCopy];
    [line appendBytes:"\n" length:1];
    NSFileHandle *link = _link;
    // Preserve ordering without blocking the menu bar on a slow panel.
    static dispatch_queue_t queue;
    static dispatch_once_t once;
    dispatch_once(&once, ^{ queue = dispatch_queue_create("device-library.panel.write", DISPATCH_QUEUE_SERIAL); });
    dispatch_async(queue, ^{ [link writeData:line error:nil]; });
}

- (void)sendActions {
    [self send:@{@"action":@"actions", @"busy":_busy.allObjects, @"messages":_messages}];
}

- (void)event:(NSDictionary *)event {
    NSString *action = event[@"action"];
    if ([action isEqual:@"status"]) [self display:event[@"status"]];
    if ([action isEqual:@"quit"]) [NSApp terminate:nil];
    if (![action isEqual:@"release"]) return;
    NSString *device = event[@"id"];
    if (![device isKindOfClass:NSString.class] || [_busy containsObject:device]) return;
    [_busy addObject:device];
    [self sendActions];
    [self run:_helper arguments:[@[@"--release",device] arrayByAddingObjectsFromArray:_launchArguments] timeout:40 result:^(NSDictionary *msg, int code) {
        [self->_busy removeObject:device];
        if ([msg[@"text"] isKindOfClass:NSString.class] && msg[@"succeeded"]) self->_messages[device] = msg;
        [self sendActions];
        [self refresh];
    }];
}

- (void)received:(NSData *)data from:(NSFileHandle *)link {
    if (_link != link) return;
    if (!data.length) {
        link.readabilityHandler = nil;
        _link = nil;
        _panel = nil;
        _pending = nil;
        _closing = NO;
        if (_reopen) { _reopen = NO; [self toggle:nil]; }
        else dispatch_async(dispatch_get_main_queue(), ^{ if (!self->_panel) malloc_zone_pressure_relief(NULL, 0); });
        return;
    }
    [_pending appendData:data];
    for (;;) {
        NSRange nl = [_pending rangeOfData:[NSData dataWithBytes:"\n" length:1] options:0 range:NSMakeRange(0,_pending.length)];
        if (nl.location == NSNotFound) return;
        NSData *line = [_pending subdataWithRange:NSMakeRange(0,nl.location)];
        [_pending replaceBytesInRange:NSMakeRange(0,NSMaxRange(nl)) withBytes:NULL length:0];
        id msg = [NSJSONSerialization JSONObjectWithData:line options:0 error:nil];
        if ([msg isKindOfClass:NSDictionary.class]) [self event:msg];
    }
}

- (void)toggle:(id)sender {
    if (_panel) {
        if (_closing) { _reopen = !_reopen; return; }
        _closing = YES;
        [self send:@{@"action":@"close"}];
        return;
    }
    NSStatusBarButton *button = _item.button;
    if (!button.window) return;
    if (!_cache) {
        // tmpfile unlinks immediately. No path, durable ledger, or stale session file.
        FILE *file = tmpfile();
        if (!file) return;
        int fd = fcntl(fileno(file), F_DUPFD_CLOEXEC, 3);
        fclose(file);
        if (fd < 0) return;
        _cache = [[NSFileHandle alloc] initWithFileDescriptor:fd closeOnDealloc:YES];
    }
    int pair[2];
    if (socketpair(AF_UNIX, SOCK_STREAM, 0, pair)) return;
    int yes=1;
    for (int i=0; i<2; ++i) { fcntl(pair[i],F_SETFD,FD_CLOEXEC); setsockopt(pair[i],SOL_SOCKET,SO_NOSIGPIPE,&yes,sizeof(yes)); }
    NSFileHandle *parent = [[NSFileHandle alloc] initWithFileDescriptor:pair[0] closeOnDealloc:YES];
    NSFileHandle *child = [[NSFileHandle alloc] initWithFileDescriptor:pair[1] closeOnDealloc:YES];
    NSRect rect = [button.window convertRectToScreen:[button convertRect:button.bounds toView:nil]];
    NSTask *task = [[NSTask alloc] init];
    task.executableURL = _helper;
    task.arguments = [@[@"--panel",NSStringFromRect(rect),NSStringFromRect(button.window.screen.visibleFrame)] arrayByAddingObjectsFromArray:_launchArguments];
    task.standardInput = child;
    task.standardOutput = _cache;
    NSError *error = nil;
    if (![task launchAndReturnError:&error]) { NSLog(@"Could not open device panel: %@",error.localizedDescription); return; }
    [child closeFile];
    _generation++;
    _panel = task;
    _link = parent;
    _pending = [NSMutableData data];
    parent.readabilityHandler = ^(NSFileHandle *source) {
        NSData *data = source.availableData;
        if (!data.length) source.readabilityHandler = nil;
        dispatch_async(dispatch_get_main_queue(), ^{ [self received:data from:source]; });
    };
    if (!_timer) _timer = [NSTimer scheduledTimerWithTimeInterval:30 repeats:YES block:^(NSTimer *timer){ [self refresh]; }];
    [self sendActions];
    [self refresh];
}
@end

int main(void) {
    @autoreleasepool {
        NSApplication *app = NSApplication.sharedApplication;
        [app setActivationPolicy:NSApplicationActivationPolicyAccessory];
        __attribute__((objc_precise_lifetime)) StatusItem *delegate = [[StatusItem alloc] init];
        app.delegate = delegate;
        [app run];
    }
    return 0;
}
