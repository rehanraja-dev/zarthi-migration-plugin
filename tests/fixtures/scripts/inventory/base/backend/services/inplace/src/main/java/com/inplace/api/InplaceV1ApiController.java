package com.inplace.api;

import com.demo.front.dto.api.InplaceV1Api;

@Controller
public class InplaceV1ApiController implements InplaceV1Api {

    private final InplaceService inplaceService;

    @Autowired
    public InplaceV1ApiController(InplaceService inplaceService) {
        this.inplaceService = inplaceService;
    }

    @Override
    public ResponseEntity<A> aV001Post(AReq req) {
        return ResponseEntity.ok(this.inplaceService.a(req));
    }

    @Override
    public ResponseEntity<B> bV001Get() {
        return ResponseEntity.ok(inplaceService.b());
    }
}
