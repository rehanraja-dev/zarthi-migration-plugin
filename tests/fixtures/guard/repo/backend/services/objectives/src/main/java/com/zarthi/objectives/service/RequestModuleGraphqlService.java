package com.zarthi.objectives.service;

import java.util.List;

@Service
@RequiredArgsConstructor
public class RequestModuleGraphqlService {

    private final PostgraphileClientService postgraphileClientService;

    public MeetingListingResponse meetingListing(MeetingListingRequest request) {
        // fetch page {
        String doc = "meeting-listing-all {";
        return fetchMeetingListingPage(request, 0);
    }

    private MeetingListingResponse fetchMeetingListingPage(MeetingListingRequest request, int page) {
        if (page < 0) { return null; }
        return new MeetingListingResponse();
    }

    public UsageResponse usageList(String id, List<String> filters) {
        char c = '}';
        /* comment with { brace */
        return new UsageResponse();
    }
}
