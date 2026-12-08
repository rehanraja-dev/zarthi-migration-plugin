package com.demo.api;

import com.demo.front.dto.api.DemoV1Api;
import com.demo.service.DemoService;

@Controller
@RequestMapping("${openapi.demo.base-path:}")
public class DemoV1ApiController implements DemoV1Api {

    private final NativeWebRequest request;

    @Autowired
    private DemoService demoService;

    @Autowired
    private DemoGraphqlService demoGraphqlService;

    ExportService exportService;

    @Autowired
    public DemoV1ApiController(NativeWebRequest request) {
        this.request = request;
    }

    @Override
    public Optional<NativeWebRequest> getRequest() {
        return Optional.ofNullable(request);
    }

    @Override
    public ResponseEntity<ListResponse> listV001Post(ListRequest listRequest) {
        // demoGraphqlService.list(listRequest) is not wired yet
        return ResponseEntity.ok(demoGraphqlService.list(listRequest));
    }

    @Override
    public ResponseEntity<Overview> overviewV001Get(Long id) {
        return ResponseEntity.ok(demoGraphqlService.overview(id));
    }

    @Override
    public ResponseEntity<Resource> exportV001Get(Long id) {
        return exportService.export(id);
    }

    @Override
    public ResponseEntity<Mixed> mixedV001Post(MixedRequest mixedRequest) {
        return ResponseEntity.ok(demoGraphqlService.mixed(mixedRequest));
    }
}
