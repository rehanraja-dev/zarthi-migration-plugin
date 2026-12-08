package com.zarthi.objectives.api;

import org.springframework.http.ResponseEntity;

@RestController
@RequiredArgsConstructor
public class RequestsModuleV1ApiController implements RequestsModuleV1Api {

    private final RequestModuleService requestModuleService;
    private final RequestModuleGraphqlService requestModuleGraphqlService;

    @Override
    public ResponseEntity<MeetingListingResponse> moduleObjectiveMeetingListingV001Post(MeetingListingRequest body) {
        return ResponseEntity.ok(requestModuleService.meetingListing(body));
    }
}
